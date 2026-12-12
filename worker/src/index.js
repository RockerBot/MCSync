// mcsync lock service: decides who is hosting the Minecraft server right now.
//
// One Durable Object holds:
//   lock - who is hosting, their Tailscale IP/port, and when their lease runs out
//   rev  - a counter bumped every time the host finishes uploading the world
//   order - the hosting order (player names, first takes over first)
//
// A host must renew its lease every ~20 s. If it stops (crash, network loss),
// the lease runs out after LEASE_MS and someone else can take over.
// Every request must carry "Authorization: Bearer <SHARED_SECRET>".

import { DurableObject } from "cloudflare:workers";

const LEASE_MS = 90_000;

const json = (obj, status = 200) =>
  new Response(JSON.stringify(obj), {
    status,
    headers: { "content-type": "application/json" },
  });

// Never hand out the token: only the host that acquired the lock knows it.
function publicLock(lock) {
  if (!lock) return null;
  const { token, ...rest } = lock;
  return rest;
}

export class HostLock extends DurableObject {
  async fetch(request) {
    const path = new URL(request.url).pathname;
    const now = Date.now();
    const storage = this.ctx.storage;

    let lock = (await storage.get("lock")) ?? null;
    if (lock && lock.expires <= now) lock = null; // lease ran out
    const rev = (await storage.get("rev")) ?? 0;
    const order = (await storage.get("order")) ?? [];

    const body =
      request.method === "POST" ? await request.json().catch(() => ({})) : {};
    const owns = lock && body.token && lock.token === body.token;

    switch (path) {
      case "/state":
        return json({ lock: publicLock(lock), rev, order, now });

      case "/order": {
        const names = body.order;
        if (!Array.isArray(names) || names.some((n) => typeof n !== "string" || !n)) {
          return json({ error: "order must be a list of names" }, 400);
        }
        if (new Set(names).size !== names.length) {
          return json({ error: "a name appears twice" }, 400);
        }
        await storage.put("order", names);
        return json({ ok: true, order: names });
      }

      case "/acquire": {
        if (!body.name) return json({ error: "name required" }, 400);
        // The same player may take the lock back (e.g. after their PC crashed).
        if (lock && lock.host !== body.name) {
          return json({ ok: false, lock: publicLock(lock), rev, now }, 409);
        }
        const fresh = {
          host: body.name,
          ip: body.ip ?? "",
          port: body.port ?? 25566,
          modpack: body.modpack ?? "",
          ready: false,
          since: now,
          expires: now + LEASE_MS,
          token: crypto.randomUUID(),
        };
        await storage.put("lock", fresh);
        return json({ ok: true, lock: publicLock(fresh), token: fresh.token, rev, now });
      }

      case "/renew": {
        if (!owns) return json({ ok: false, lock: publicLock(lock), rev, now }, 409);
        lock.expires = now + LEASE_MS;
        if (typeof body.ready === "boolean") lock.ready = body.ready;
        await storage.put("lock", lock);
        return json({ ok: true, lock: publicLock(lock), rev, now });
      }

      case "/commit": {
        // Called after the host finished uploading the world.
        if (!owns) return json({ ok: false, lock: publicLock(lock), rev, now }, 409);
        const next = rev + 1;
        lock.expires = now + LEASE_MS;
        await storage.put({ rev: next, lock });
        return json({ ok: true, rev: next, now });
      }

      case "/release":
        if (owns) await storage.delete("lock");
        return json({ ok: true });

      case "/force-release":
        await storage.delete("lock");
        return json({ ok: true });
    }
    return json({ error: "not found" }, 404);
  }
}

export default {
  async fetch(request, env) {
    const auth = request.headers.get("authorization") ?? "";
    if (!env.SHARED_SECRET || auth !== `Bearer ${env.SHARED_SECRET}`) {
      return json({ error: "unauthorized" }, 401);
    }
    const stub = env.HOST_LOCK.get(env.HOST_LOCK.idFromName("main"));
    return stub.fetch(request);
  },
};
