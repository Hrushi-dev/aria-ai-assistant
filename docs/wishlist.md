# Project Aria — Wishlist (Post-Project)

Features parked until core Telegram + Voice + background browser tasks are complete.

- [ ] **Visi Agent Face** — https://github.com/joshkim456/visi
  - **What it is:** React `<Visi>` canvas avatar with transparent background, 11 expressions (`calm`, `warm`, `curious`, `unsure`, `delighted`, `startled`, `angry`, `deflated`, `docile`, `disdainful`, `neutral`), activity states (`listen`, `think`, `speak`, `work`, `idle`), gestures (`soft-nod`, `shake`, `tilt`, `glance`), and an `expressTool` helper for LLM control.
  - **Where it fits later:** `aria-dashboard/` (map voice/Telegram/tool states directly to `listen`/`think`/`speak`/`work`/`idle` + expressions).
  - **Note:** Visi is a React component, whereas `aria-dashboard/server.py` currently serves plain HTML/JS — plan a tiny frontend build or standalone embed when adding it.
