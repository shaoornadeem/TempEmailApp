/**
 * GhostMail Tray - Free Custom Domain Catch-All Worker for Cloudflare Email Routing
 *
 * Setup (100% free tier):
 * 1. Create a Cloudflare KV Namespace named EMAIL_STORE and bind it as `EMAIL_STORE`.
 * 2. Set an Environment Variable Secret named `AUTH_TOKEN` (any random password).
 * 3. Deploy this Worker, then in Cloudflare Dashboard -> Email -> Email Routing -> Routing Rules,
 *    set the Catch-All rule action to "Send to a Worker" and choose this Worker.
 * 4. Add your Worker URL and AUTH_TOKEN in GhostMail Tray -> Custom Domains & IMAP tab.
 */

export default {
  async email(message, env, ctx) {
    const rawText = await new Response(message.raw).text();
    const id = `${Date.now()}_${Math.random().toString(36).slice(2, 10)}`;
    const record = {
      id,
      to: (message.to || "").toLowerCase(),
      from: message.from || "",
      subject: message.headers.get("subject") || "(No Subject)",
      received_at: new Date().toISOString(),
      raw: rawText,
    };

    const existingRaw = await env.EMAIL_STORE.get("inbox_messages");
    const list = existingRaw ? JSON.parse(existingRaw) : [];
    list.unshift(record);
    // Keep latest 50 catch-all messages in KV (7-day TTL)
    await env.EMAIL_STORE.put("inbox_messages", JSON.stringify(list.slice(0, 50)), {
      expirationTtl: 60 * 60 * 24 * 7,
    });
  },

  async fetch(request, env, ctx) {
    const auth = request.headers.get("Authorization") || "";
    if (env.AUTH_TOKEN && auth !== `Bearer ${env.AUTH_TOKEN}`) {
      return new Response(JSON.stringify({ error: "Unauthorized" }), {
        status: 401,
        headers: { "Content-Type": "application/json" },
      });
    }

    const url = new URL(request.url);
    if (request.method === "GET" && url.pathname === "/messages") {
      const toFilter = (url.searchParams.get("to") || "").trim().toLowerCase();
      const raw = await env.EMAIL_STORE.get("inbox_messages");
      let messages = raw ? JSON.parse(raw) : [];
      if (toFilter) {
        messages = messages.filter((m) => m.to === toFilter);
      }
      return new Response(JSON.stringify({ messages }), {
        headers: { "Content-Type": "application/json" },
      });
    }

    return new Response(JSON.stringify({ ok: true, service: "GhostMail Cloudflare Catch-All" }), {
      headers: { "Content-Type": "application/json" },
    });
  },
};
