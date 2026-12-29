/**
 * Zero-dependency Vercel Serverless API Proxy to Railway FastAPI backend.
 *
 * Proxies read-only GET/HEAD `/api/*` requests to `${RAILWAY_API_URL}${req.url}`,
 * forwarding `Authorization` upstream and `Content-Type` / `WWW-Authenticate` back
 * so HTTP Basic Auth works seamlessly with zero secrets in frontend code.
 */

const TIMEOUT_MS = 15000;

module.exports = async function handler(req, res) {
  const method = (req.method || "GET").toUpperCase();
  if (method !== "GET" && method !== "HEAD") {
    res.setHeader("Allow", "GET, HEAD");
    res.status(405).json({ error: "Method not allowed (read-only proxy)" });
    return;
  }

  const rawBase = (process.env.RAILWAY_API_URL || "").trim();
  if (!rawBase) {
    res.status(503).json({ error: "RAILWAY_API_URL not configured" });
    return;
  }
  const baseUrl = rawBase.replace(/\/+$/, "");

  const reqUrl = req.url || "";
  if (!reqUrl.startsWith("/api/")) {
    res.status(400).json({ error: "Invalid proxy path" });
    return;
  }

  const targetUrl = `${baseUrl}${reqUrl}`;
  const headers = {};
  if (req.headers.authorization) {
    headers.authorization = req.headers.authorization;
  }
  if (req.headers.accept) {
    headers.accept = req.headers.accept;
  }

  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), TIMEOUT_MS);

  try {
    const upstream = await fetch(targetUrl, {
      method,
      headers,
      signal: controller.signal,
    });

    const contentType = upstream.headers.get("content-type");
    if (contentType) {
      res.setHeader("Content-Type", contentType);
    }
    const wwwAuth = upstream.headers.get("www-authenticate");
    if (wwwAuth) {
      res.setHeader("WWW-Authenticate", wwwAuth);
    }

    res.status(upstream.status);
    if (method === "HEAD") {
      res.end();
      return;
    }

    const body = Buffer.from(await upstream.arrayBuffer());
    res.send(body);
  } catch (err) {
    const isTimeout = err && err.name === "AbortError";
    res.status(502).json({
      error: isTimeout
        ? "Upstream Railway backend timed out (cold-starting or busy)"
        : "Upstream Railway backend unreachable or cold-starting",
    });
  } finally {
    clearTimeout(timer);
  }
};
