# Demo checklist

Work through this before recording. Every item exists so the recording shows real system behaviour.

## The day before

- [ ] Public deployment is up: `curl https://<gateway>/health/ready` returns `ready` with Redis and
      Postgres `ok` and `shadow_eval_workers.live ≥ 1`.
- [ ] `python scripts/smoke_test.py --base-url https://<gateway> ...` passes against the deployment
      (it restores everything it changes).
- [ ] The dashboard opens behind Basic auth, and the header shows the live stream as connected.
- [ ] `GATEWAY_CHAOS_ENABLED=true` on the deployment (chaos still needs the admin token).
- [ ] The benchmark report is generated (`docs/BENCHMARK_REPORT.md`), and the numbers in `SCRIPT.md`
      match it.
- [ ] A fallback recording of the full demo exists (screen capture of a good run). If a live
      service fails during judging, play it and say that it is a recording.

## One hour before

- [ ] Warm the services. Render instances are paid and always on, but send a few requests anyway:
      `python scripts/demo_traffic.py --url https://<gateway> --api-key ... --requests 40 --rpm 20`.
      The dashboard Overview should then show real traffic, a tier split and costs.
- [ ] Reset to a known state from Settings or with the API:
  - threshold `0.55` and adaptive mode on (`PATCH /admin/routing/threshold`, then
    `POST /admin/routing/adaptive-mode`)
  - no active chaos rules (`GET /admin/chaos` → `active: []`)
  - all breakers CLOSED (`POST /admin/circuit-breakers/{model}/reset`)
- [ ] For the Shadow-Eval segment, set the sample rate to **1.0** in Settings so every Fast answer
      is judged during the demo. Say that you did this on camera. Set it back to 0.10 afterwards.
- [ ] Check the NIM key has quota left: `make nim-test`, or one request per model.

## Screen setup

- [ ] Browser zoom 125–150 %, so the dashboard numbers are readable at 1080p.
- [ ] A terminal with a large font (≥ 18 pt) and the request commands pasted in advance.
- [ ] **No secrets on screen.** Load keys from environment variables (`$GATEWAY_API_KEY`), never type
      them. Close `.env` files, the Render/Vercel env pages and shell history.
- [ ] Notifications off, unrelated tabs closed.
- [ ] Window layout: the dashboard on the left (about two-thirds), the terminal on the right.

## During recording

- [ ] Use the deployed URLs, not localhost.
- [ ] Never claim zero dropped requests or guaranteed quality. Describe what happened in this run.
- [ ] Call the prices **simulated** and the quality **judge-estimated**.
- [ ] If something fails live, say so and show the error handling. It is part of the product.

## After

- [ ] Restore the sample rate to 0.10, clear chaos, reset breakers.
- [ ] Upload the video (unlisted or public as the submission requires) and add the link to
      `submission/links.md`.
