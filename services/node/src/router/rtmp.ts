import express from "express";
import { z } from "zod";
import { DEFAULT_RTMP_PULL_URL, pythonHost } from "../config.js";
import { v4 as uuidv4 } from "uuid";
import { runPipelines } from "../runPipeLines.js";
import { incSessionStopped, setRtmpAuthEnabled } from "../monitoring/metrics.js";
import {
  createSessionLifecycle,
  type SessionLifecycle,
} from "../usecases/SessionLifecycle.js";

const PY_HOST = pythonHost;

const DEFAULT_PUBLISH_DONE_GRACE_SEC = 120;

// Thirty minutes, not two: this window is the human gap between opening the app
// and starting OBS, not a network flap. Generous on purpose — the session it
// closes may have real listeners attached, and teardown drops their sockets
// with CLOSE_SESSION_ENDED (4410), which the client contract says not to retry
// (handover §2-1). Someone opening the app before the service must not be
// kicked. The 2026-08-24 incident alerted for 90 minutes, so 30 still cuts it
// by two thirds. Arriving audio re-arms the timer, so a live broadcast never
// expires no matter how long this is.
const DEFAULT_NO_PUBLISHER_GRACE_SEC = 1800;

// One hour without audio (user decision 2026-12-26). The 2026-12-25 service had
// a gap of about ten minutes, and closing too early drops listeners with 4410.
// The monitor alert text says "1시간" — change it along with this default.
const DEFAULT_NO_AUDIO_SEC = 3600;

// Read per call rather than at import: the grace window is an operational
// knob (church network quality), and reading it live keeps it overridable in
// tests — same reason RTMP_PUBLISH_KEY is read inside the handler.
function publishDoneGraceMs(): number {
  const raw = Number(process.env.RTMP_PUBLISH_DONE_GRACE_SEC);
  const seconds =
    Number.isFinite(raw) && raw > 0 ? raw : DEFAULT_PUBLISH_DONE_GRACE_SEC;
  return seconds * 1000;
}

function noPublisherGraceMs(): number {
  const raw = Number(process.env.RTMP_NO_PUBLISHER_GRACE_SEC);
  const seconds =
    Number.isFinite(raw) && raw > 0 ? raw : DEFAULT_NO_PUBLISHER_GRACE_SEC;
  return seconds * 1000;
}

export function noAudioMs(): number {
  const raw = Number(process.env.RTMP_NO_AUDIO_SEC);
  const seconds = Number.isFinite(raw) && raw > 0 ? raw : DEFAULT_NO_AUDIO_SEC;
  return seconds * 1000;
}

// nginx-rtmp posts its notify hooks as urlencoded form fields. Only the four
// fields we act on are declared; nginx sends a dozen more (app, tcurl, flashver,
// …) and passthrough is fine because nothing downstream reads the rest.
// Verified against the live dev stack 2026-08-09: `name` is present on both
// on_publish and on_publish_done.
const hookBodySchema = z.object({
  key: z.string().optional(),
  clientid: z.string().optional(),
  addr: z.string().optional(),
  name: z.string().optional(),
});

// The one stream node accepts, derived from the URL ffmpeg actually pulls so
// the two can never disagree (see config.ts). Read per call for the same reason
// RTMP_PUBLISH_KEY is: container env and tests must both take effect.
function expectedStreamName(): string {
  const pullUrl = process.env.RTMP_PULL_URL || DEFAULT_RTMP_PULL_URL;
  const path = (pullUrl.split(/[?#]/, 1)[0] ?? "").replace(/\/+$/, "");
  return path.slice(path.lastIndexOf("/") + 1);
}

// A second OBS publishing under a DIFFERENT stream name is not rejected by
// nginx — only a same-name duplicate hits "Already publishing" (measured
// 2026-08-09). So nginx accepts it, the hook fires, and that publisher's
// clientid starts steering this node's single session slot. node has to be the
// one that says no.
//
// Fails OPEN when the name cannot be checked (no `name` field, or a
// RTMP_PULL_URL with no path segment): same call as RTMP_PUBLISH_KEY being
// unset. A config typo that silently denies every publisher would take the
// whole service down mid-worship, which is worse than the risk it removes.
function isForeignStream(name: string | undefined): boolean {
  const expected = expectedStreamName();
  if (!expected || name === undefined) return false;
  return name !== expected;
}

const stopBodySchema = z.object({
  sessionId: z.string().min(1),
});

const startBodySchema = z.object({
  sourceLang: z.string().min(1).default("ko-KR"),
  targetLang: z.string().min(1).default("en-US"),
});

export function createRtmpRouter(lifecycle: SessionLifecycle): express.Router {
  const router = express.Router();

  // nginx-rtmp on_publish hook: called before a publisher (OBS) is accepted.
  // The stream key rides in the stream-name args (`translation?key=SECRET`)
  // which nginx-rtmp forwards as urlencoded form fields; 2xx allows, non-2xx
  // denies. With RTMP_PUBLISH_KEY unset the hook allows everything (auth off)
  // so this code can ship before the church OBS / ENV_PROD are updated.
  router.post(
    "/rtmp/on-publish",
    express.urlencoded({ extended: false }),
    (req, res) => {
      const body = hookBodySchema.safeParse(req.body ?? {});
      const hook = body.success ? body.data : {};
      const configuredKey = process.env.RTMP_PUBLISH_KEY;
      setRtmpAuthEnabled(Boolean(configuredKey));

      // Before the key check, and unconditional on it: a wrong stream is wrong
      // even from someone holding the key. Denying here is what keeps the
      // publisher out of the lifecycle entirely — a 403'd publisher gets no
      // on_publish_done from nginx either (measured 2026-08-09), so it cannot
      // touch the session at all.
      if (isForeignStream(hook.name)) {
        console.warn(
          `rtmp on_publish: denied stream "${hook.name}" from ${
            hook.addr ?? "unknown"
          } — only "${expectedStreamName()}" is accepted`
        );
        return res.status(403).end();
      }

      if (!configuredKey) {
        console.warn(
          "rtmp on_publish: RTMP_PUBLISH_KEY not set — allowing publish (auth disabled)"
        );
        lifecycle.publisherReturned(hook.clientid ?? null);
        return res.status(200).end();
      }
      if (hook.key === configuredKey) {
        lifecycle.publisherReturned(hook.clientid ?? null);
        return res.status(200).end();
      }
      console.warn(
        `rtmp on_publish: denied publish from ${hook.addr ?? "unknown"}`
      );
      return res.status(403).end();
    }
  );

  // nginx-rtmp on_publish_done: fires when the PUBLISHER disconnects. Verified
  // against nginx-rtmp-module 1.2.2 that a player detaching fires on_play_done
  // only, so node's own ffmpeg pull retrying never reaches this route — which
  // is why on_done (fires for both) must not be used here.
  //
  // The route is reachable from the internet (nginx does not gate /api/), so
  // it repeats the on_publish key check: without it a single unauthenticated
  // POST would end the broadcast one grace window later.
  router.post(
    "/rtmp/on-publish-done",
    express.urlencoded({ extended: false }),
    (req, res) => {
      const body = hookBodySchema.safeParse(req.body ?? {});
      const hook = body.success ? body.data : {};
      const configuredKey = process.env.RTMP_PUBLISH_KEY;

      if (isForeignStream(hook.name)) {
        console.warn(
          `rtmp on_publish_done: rejected stream "${hook.name}" from ${
            hook.addr ?? "unknown"
          }`
        );
        return res.status(403).end();
      }

      // Deliberately mirrors on_publish above, positive match and all: both
      // hooks guard the same trust boundary, and writing this one as
      // "reject if key set and mismatched" leaves an opening the moment
      // someone edits the condition. Only two branches reach publisherDone.
      if (!configuredKey) {
        console.warn(
          "rtmp on_publish_done: RTMP_PUBLISH_KEY not set — accepting hook (auth disabled)"
        );
        lifecycle.publisherDone(hook.clientid ?? null);
        return res.status(200).end();
      }
      if (hook.key === configuredKey) {
        lifecycle.publisherDone(hook.clientid ?? null);
        return res.status(200).end();
      }
      console.warn(
        `rtmp on_publish_done: rejected from ${hook.addr ?? "unknown"}`
      );
      return res.status(403).end();
    }
  );

  router.post("/sessions/start", async (req, res) => {
    const body = startBodySchema.safeParse(req.body ?? {});
    if (!body.success) {
      return res.status(400).json({ error: "Invalid language selection" });
    }

    try {
      // P1 D1: 라이브 세션이 있으면 join 이고, 응답은 joined=true 와 **그 세션의
      // 실제 언어**를 싣는다 (요청한 언어가 아니다 — 방송은 이미 한 언어로 돌고
      // 있다). 앱은 모르는 필드를 무시하므로(mvp/lib/type.dart) 앱 배포 없이 나간다.
      const result = await lifecycle.start(body.data);
      return res.status(202).json(result);
    } catch (err) {
      console.error("session start failed", err);
      return res.status(500).json({ error: "Failed to start session" });
    }
  });

  router.post("/sessions/stop", async (req, res) => {
    const body = stopBodySchema.safeParse(req.body ?? {});
    if (!body.success) {
      return res.status(400).json({ error: "sessionId required" });
    }

    try {
      // P1 D4: 어느 경로든 200 이고 방송은 유지된다. 앱의 [정지] 는 이제 그저
      // 로컬 UI 상태를 되돌리는 버튼이다 — 400 을 돌려주면 남의 방송을 못 껐다는
      // 이유로 사용자에게 에러가 뜬다.
      const outcome = await lifecycle.stopBySessionId(body.data.sessionId);
      if (outcome === "mismatch") {
        console.warn(
          `session stop: ${body.data.sessionId} is not the live session (ignored)`
        );
      }
      return res.status(200).json({ ok: true, stopped: false, outcome });
    } catch (err) {
      console.error("Error stopping session:", err);
      return res.status(500).json({ error: "Failed to stop session" });
    }
  });

  return router;
}

const defaultLifecycle = createSessionLifecycle({
  newSessionId: () => uuidv4(),
  startPipeline: runPipelines,
  startPythonSession: async ({ sessionId, sourceLang, targetLang }) => {
    const r = await fetch(`${PY_HOST}/internal/sessions/start`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ sessionId, sourceLang, targetLang }),
    });
    const payload = (await r.json()) as { webSocketUrl: string };
    if (!r.ok) throw new Error(`python session start failed: ${r.status}`);
    return payload;
  },
  // Unlike before, a non-2xx here is surfaced instead of swallowed: reporting
  // a stop that python never applied is what left sessions open in the first
  // place.
  stopPythonSession: async (sessionId) => {
    const r = await fetch(`${PY_HOST}/internal/sessions/stop`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ sessionId }),
    });
    if (!r.ok) throw new Error(`python session stop failed: ${r.status}`);
  },
  recordStop: incSessionStopped,
  graceMs: publishDoneGraceMs,
  noPublisherGraceMs,
  noAudioMs,
});

export default createRtmpRouter(defaultLifecycle);
