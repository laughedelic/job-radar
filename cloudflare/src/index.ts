/**
 * Runs Job Radar in one Cloudflare container that sleeps when nobody needs it.
 *
 * Every request goes to a single Durable Object ("main"), which owns the
 * container: it starts it on the first visit, forwards traffic to the app,
 * checks every few minutes whether queued or scheduled work needs it, and
 * stops it after an idle period. Before stopping it asks the app when the next
 * scheduled run is due and sets an alarm to wake up in time. A cron trigger is
 * a backstop that wakes the app a few times a day regardless.
 *
 * The app's SQLite database lives on the container disk, which Cloudflare wipes
 * whenever the container stops; Litestream inside the container restores it
 * from R2 on start and streams every change back (see container/supervisor.py).
 */
import { DurableObject } from "cloudflare:workers";

const APP_PORT = 8805;
const DB_PATH = "/app/data/job-radar.sqlite3";
const CHECK_EVERY_MS = 5 * 60_000;
/** Cloudflare stops the container on its own if the alarm loop ever breaks. */
const SAFETY_TIMEOUT_MS = 30 * 60_000;
/** Web and worker get 95 s to finish, then Litestream up to 40 s for its final sync. */
const STOP_GRACE_MS = 150_000;
/** First start includes the image pull and the database restore. */
const START_TIMEOUT_MS = 5 * 60_000;
/** How long a page view waits before showing "starting" instead. */
const PAGE_WAIT_MS = 15_000;
/** After a deploy, an outdated container restarts once nobody has clicked for this long. */
const UPDATE_QUIET_MS = 2 * 60_000;
const MAX_FAILED_CHECKS = 6;

/** Settings forwarded to the container when set (secrets or vars). */
const FORWARDED = [
  "JOB_RADAR_MASTER_KEY",
  "JOB_RADAR_ADMIN_EMAIL",
  "JOB_RADAR_ADMIN_PASSWORD",
  "ANTHROPIC_API_KEY",
  "JOB_RADAR_BACKUP",
  "R2_ACCOUNT_ID",
  "R2_BUCKET",
  "R2_ACCESS_KEY_ID",
  "R2_SECRET_ACCESS_KEY",
  "JOB_RADAR_ALLOWED_HOSTS",
  "JOB_RADAR_TRUSTED_PROXIES",
  "JOB_RADAR_REQUIRE_ADMIN_APPROVAL",
  "JOB_RADAR_WORKER_CONCURRENCY",
  "GOOGLE_CLIENT_ID",
  "GOOGLE_CLIENT_SECRET",
  "SMTP_HOST",
  "SMTP_PORT",
  "SMTP_USERNAME",
  "SMTP_PASSWORD",
  "SMTP_FROM",
  "ADMIN_ALERT_EMAIL",
  "ADMIN_HEALTH_DIGEST_UTC_HOUR",
] as const;

type Settings = Env &
  Partial<Record<(typeof FORWARDED)[number] | "JOB_RADAR_PUBLIC_ORIGIN" | "CONTAINER_INSTANCE" | "IDLE_MINUTES", string>>;

type Activity = { busy: boolean; reasons: string[]; next_due: number | null };

const INSTANCES = ["lite", "basic", "standard-1", "standard-2", "standard-3", "standard-4"] as const;
type Instance = (typeof INSTANCES)[number];

const sleep = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms));

export class JobRadar extends DurableObject<Settings> {
  private readonly container: Container;
  private ready: Promise<void> | null = null;
  private stopping: Promise<void> | null = null;
  private exited: Promise<void> | null = null;
  private lastRequestSaved = 0;

  constructor(ctx: DurableObjectState, env: Settings) {
    super(ctx, env);
    if (!ctx.container) throw new Error("No container is configured for this Durable Object");
    this.container = ctx.container;
    if (this.container.running) {
      // After a deploy or eviction the timeout and the exit watcher are gone.
      ctx.blockConcurrencyWhile(async () => {
        await this.container.setInactivityTimeout(SAFETY_TIMEOUT_MS);
        await this.scheduleCheck();
      });
      this.watchExit();
    }
  }

  override async fetch(request: Request): Promise<Response> {
    const url = new URL(request.url);
    const origin = await this.origin(url);
    if (!origin) return new Response("Job Radar must be served over HTTPS.", { status: 400 });
    await this.noteRequest();
    if (this.stopping) await this.stopping;

    const ready = this.ensureReady(origin);
    const wantsPage =
      (request.method === "GET" || request.method === "HEAD") &&
      (request.headers.get("Accept") ?? "").includes("text/html");
    try {
      if (wantsPage) {
        const started = await Promise.race([ready.then(() => true), sleep(PAGE_WAIT_MS).then(() => false)]);
        if (!started) return startingPage();
      } else {
        await ready;
      }
    } catch (error) {
      console.error("Job Radar did not start", error);
      return new Response("Job Radar could not start. The Worker logs (wrangler tail) show why.", {
        status: 502,
        headers: { "Content-Type": "text/plain; charset=utf-8", "Retry-After": "30" },
      });
    }

    const headers = new Headers(request.headers);
    // The app trusts these only from the private network the Durable Object uses.
    headers.set("X-Forwarded-For", request.headers.get("CF-Connecting-IP") ?? "");
    headers.set("X-Forwarded-Proto", url.protocol.slice(0, -1));
    return this.container.getTcpPort(APP_PORT).fetch(new Request(request, { headers, redirect: "manual" }));
  }

  /** Cron backstop: start the app (if needed) and keep the check loop going. */
  async wake(reason: string): Promise<void> {
    const origin = await this.origin();
    if (!origin) {
      console.log(`Skipping ${reason} wake-up: open the site once or set JOB_RADAR_PUBLIC_ORIGIN first`);
      return;
    }
    if (this.stopping) await this.stopping;
    await this.ensureReady(origin);
  }

  override async alarm(): Promise<void> {
    const now = Date.now();
    if (!this.container.running) {
      const wakeAt = await this.ctx.storage.get<number>("wakeAt");
      if (wakeAt !== undefined && wakeAt > now + 60_000) {
        await this.ctx.storage.setAlarm(wakeAt);
      } else if (wakeAt !== undefined) {
        await this.ctx.storage.delete("wakeAt");
        await this.wake("scheduled run");
      }
      return;
    }

    await this.container.setInactivityTimeout(SAFETY_TIMEOUT_MS);
    let activity: Activity | null = null;
    try {
      activity = await this.activity();
      await this.ctx.storage.put("failedChecks", 0);
    } catch (error) {
      console.error("Activity check failed", error);
      await this.ctx.storage.put("failedChecks", ((await this.ctx.storage.get<number>("failedChecks")) ?? 0) + 1);
    }
    if (activity?.busy) await this.ctx.storage.put("lastBusy", now);

    const state = await this.ctx.storage.get<number>(["lastRequest", "startedAt", "lastBusy", "failedChecks"]);
    const lastRequest = state.get("lastRequest") ?? 0;
    const quietSince = Math.max(lastRequest, state.get("startedAt") ?? 0, state.get("lastBusy") ?? 0);
    const idle = now - quietSince >= this.idleMs();
    const dueSoon = activity?.next_due != null && activity.next_due * 1000 - now < this.idleMs();
    const outdated = idle ? false : (await this.outdated()) && now - lastRequest >= UPDATE_QUIET_MS;
    const canStop = activity
      ? !activity.busy && !dueSoon && (idle || outdated)
      : (state.get("failedChecks") ?? 0) >= MAX_FAILED_CHECKS && idle;

    if (!canStop) {
      await this.ctx.storage.setAlarm(now + CHECK_EVERY_MS);
      return;
    }
    await this.stop(outdated ? "a new image was deployed" : "idle");
    if (activity?.next_due != null) {
      const wakeAt = Math.max(activity.next_due * 1000, Date.now() + 60_000);
      await this.ctx.storage.put("wakeAt", wakeAt);
      await this.ctx.storage.setAlarm(wakeAt);
      console.log(`Next wake-up for scheduled work at ${new Date(wakeAt).toISOString()}`);
    }
  }

  private ensureReady(origin: string): Promise<void> {
    if (!this.ready) {
      this.ready = this.boot(origin).catch((error) => {
        this.ready = null;
        throw error;
      });
    }
    return this.ready;
  }

  private async boot(origin: string): Promise<void> {
    if (!this.container.running) {
      console.log("Starting the Job Radar container");
      this.container.start({
        image: this.container.images.base,
        instance: this.instance(),
        enableInternet: true,
        env: this.containerEnv(origin),
      });
      await this.ctx.storage.put("startedAt", Date.now());
      await this.ctx.storage.delete("wakeAt");
      await this.container.setInactivityTimeout(SAFETY_TIMEOUT_MS);
      this.watchExit();
      await this.scheduleCheck();
    }
    const deadline = Date.now() + START_TIMEOUT_MS;
    while (Date.now() < deadline) {
      if (!this.container.running) throw new Error("The container stopped while starting");
      try {
        const health = await this.container
          .getTcpPort(APP_PORT)
          .fetch(`${origin}/healthz`, { signal: AbortSignal.timeout(5_000) });
        await health.body?.cancel();
        if (health.ok) return;
      } catch {
        // Not listening yet.
      }
      await sleep(1_000);
    }
    throw new Error("The app did not become healthy in time");
  }

  private watchExit(): void {
    this.exited = this.container.monitor().then(
      () => console.log("Job Radar container stopped"),
      (error) => console.error("Job Radar container exited with an error", error),
    );
    this.exited.finally(() => {
      this.ready = null;
    });
  }

  private stop(reason: string): Promise<void> {
    this.stopping ??= (async () => {
      console.log(`Stopping the Job Radar container: ${reason}`);
      const exited = this.exited ?? Promise.resolve();
      this.container.signal(15);
      const stopped = await Promise.race([exited.then(() => true), sleep(STOP_GRACE_MS).then(() => false)]);
      if (!stopped && this.container.running) {
        console.error("Graceful stop timed out; destroying the container");
        await this.container.destroy();
      }
      this.ready = null;
    })().finally(() => {
      this.stopping = null;
    });
    return this.stopping;
  }

  private async activity(): Promise<Activity> {
    const process = await this.container.exec(["/app/.venv/bin/job-radar", "--db", DB_PATH, "activity"], {
      user: "1000:1000",
      signal: AbortSignal.timeout(30_000),
    });
    const output = await process.output();
    const text = new TextDecoder().decode(output.stdout);
    if (output.exitCode !== 0) {
      throw new Error(`activity exited with ${output.exitCode}: ${new TextDecoder().decode(output.stderr).slice(-500)}`);
    }
    const result = JSON.parse(text) as Activity;
    if (typeof result.busy !== "boolean") throw new Error("Unexpected activity response");
    return result;
  }

  private async outdated(): Promise<boolean> {
    const info = await this.container.inspect();
    return Boolean(info?.image) && info!.image !== this.container.images.base;
  }

  private async scheduleCheck(): Promise<void> {
    const alarm = await this.ctx.storage.getAlarm();
    const next = Date.now() + CHECK_EVERY_MS;
    if (alarm === null || alarm > next) await this.ctx.storage.setAlarm(next);
  }

  private async noteRequest(): Promise<void> {
    const now = Date.now();
    if (now - this.lastRequestSaved < 30_000) return;
    this.lastRequestSaved = now;
    await this.ctx.storage.put("lastRequest", now);
  }

  /** JOB_RADAR_PUBLIC_ORIGIN, or the first HTTPS origin this Worker was reached on. */
  private async origin(url?: URL): Promise<string | null> {
    const configured = this.env.JOB_RADAR_PUBLIC_ORIGIN?.trim().replace(/\/+$/, "");
    if (configured) return configured;
    const saved = await this.ctx.storage.get<string>("origin");
    if (saved) return saved;
    if (url?.protocol !== "https:") return null;
    await this.ctx.storage.put("origin", url.origin);
    return url.origin;
  }

  private containerEnv(origin: string): Record<string, string> {
    const env: Record<string, string> = { JOB_RADAR_PUBLIC_ORIGIN: origin };
    for (const name of FORWARDED) {
      const value = this.env[name];
      if (typeof value === "string" && value.trim() !== "") env[name] = value;
    }
    return env;
  }

  private instance(): Instance {
    const wanted = (this.env.CONTAINER_INSTANCE ?? "standard-1") as Instance;
    return INSTANCES.includes(wanted) ? wanted : "standard-1";
  }

  private idleMs(): number {
    const minutes = Number(this.env.IDLE_MINUTES ?? "15");
    return (Number.isFinite(minutes) && minutes >= 5 ? minutes : 15) * 60_000;
  }
}

function startingPage(): Response {
  const html = `<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="5"><title>Job Radar is starting</title>
<style>body{font:16px/1.5 system-ui,sans-serif;margin:0;display:grid;place-items:center;min-height:100vh;background:#f6f7f9;color:#1d2330}
main{max-width:28rem;padding:2rem;text-align:center}@media(prefers-color-scheme:dark){body{background:#14171c;color:#e6e8eb}}</style></head>
<body><main><h1>Job Radar is waking up</h1><p>It sleeps while nobody uses it. This page reloads by itself in a few seconds.</p></main></body></html>`;
  return new Response(html, {
    status: 503,
    headers: { "Content-Type": "text/html; charset=utf-8", "Retry-After": "5", "Cache-Control": "no-store" },
  });
}

export default {
  async fetch(request, env): Promise<Response> {
    return env.JOB_RADAR.getByName("main").fetch(request);
  },
  async scheduled(controller, env, ctx): Promise<void> {
    ctx.waitUntil(env.JOB_RADAR.getByName("main").wake(`cron ${controller.cron}`));
  },
} satisfies ExportedHandler<Settings>;
