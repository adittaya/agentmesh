# whatever.md (working notes)

See `MEMORY_CONTEXT.md` for full project context.

## Latest (2026-12-10)
- Pushed fixes: `c72106c` (public agent upload/files/delete endpoints, R2 wiring/fallback hardening), `879c6a4` (R2 preferred when configured), `098bf77` (D1 `agentmesh-db` bound in `cloudflare/wrangler.toml`), `60c1237` (memory notes), `d85f21f` (S3-compatible/Tigris direct presigned upload init/complete + download-url endpoints; generic S3 env config).
- Live deploy still needed for public upload 401 fix on `https://agentmesh-aoq.pages.dev`.
- R2 API creation blocked by Cloudflare account billing activation (`10042`); cannot enable via API token.
- Main bottleneck is file-byte path through Render/Worker/Supabase, not DB metadata. Gemini MCP client is network-restricted/no curl; execution happens in Google Colab.
- Target migration: CF Workers+TS+Hono+MCP SDK, D1, Better Auth Google OAuth, Tigris S3 presigned direct multipart transfers, compact MCP artifact refs. Plan before rewrite.
- Next safest step: set Tigris S3 env vars in `.env` (no secrets in chat), deploy latest main, then use presigned init/PUT/complete flow from Colab.
