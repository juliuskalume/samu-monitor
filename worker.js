const ALLOWED_HOSTS = new Set([
  "yazilimmuhendisligi.samsun.edu.tr",
  "mf.samsun.edu.tr",
  "samsun.edu.tr",
]);

const USER_AGENT =
  "Mozilla/5.0 (Windows NT 10.0; Win64; x64) " +
  "AppleWebKit/537.36 (KHTML, like Gecko) " +
  "Chrome/131.0.0.0 Safari/537.36";

export default {
  async fetch(request, env) {
    const url = new URL(request.url);

    const secret = request.headers.get("x-relay-secret");
    if (!secret || secret !== env.RELAY_SECRET) {
      return new Response("forbidden", { status: 403 });
    }

    const target = url.searchParams.get("url");
    if (!target) return new Response("missing url", { status: 400 });

    let targetUrl;
    try {
      targetUrl = new URL(target);
    } catch {
      return new Response("bad url", { status: 400 });
    }

    if (!ALLOWED_HOSTS.has(targetUrl.hostname)) {
      return new Response("host not allowed", { status: 403 });
    }

    const upstream = await fetch(targetUrl.toString(), {
      method: "GET",
      headers: {
        "user-agent": request.headers.get("user-agent") || USER_AGENT,
        accept:
          "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "accept-language": "tr-TR,tr;q=0.9,en-US;q=0.8,en;q=0.7",
      },
      redirect: "follow",
      cf: { cacheTtl: 0 },
    });

    const isChallenge =
      upstream.headers.get("cf-mitigated") === "challenge" ||
      (upstream.status === 403 &&
        (upstream.headers.get("content-type") || "").includes("text/html"));

    return new Response(upstream.body, {
      status: upstream.status,
      headers: {
        "content-type": upstream.headers.get("content-type") || "text/html",
        "x-relay-upstream-status": String(upstream.status),
        "x-relay-challenge": isChallenge ? "1" : "0",
      },
    });
  },
};
