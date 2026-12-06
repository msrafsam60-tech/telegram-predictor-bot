# 🤖 FS VC JOINER — Railway Edition

Telegram Live VC joiner with **approval-first access**, **personal accounts**, **shared pool via Access Key**,
**Command Center dashboard**, **SEND REACT**, **QR / Session-String login**, a full **Admin Panel** and an
in-bot **Emoji Manager**. Every bot message is English, bold and card-styled.

## 👥 How access works
| Who | What they get |
|---|---|
| **New user** | `/start` → request goes to the admins → **Approve / Reject** |
| **Approved user (Member)** | Adds **their own accounts** (ADD ACCOUNT) and runs them (JOIN LIVE, JOIN CH/GRP, SEND REACT…) |
| **User with an Access Key (Premium)** | Unlocks the **admin's shared account pool**. `SWITCH ACCESS` toggles *personal ⇄ shared* |
| **Owner / Admin** | Everything + ADMIN PANEL. Accounts they add form the shared pool |

User keyboard: `JOIN LIVE · JOIN CH/GRP · ADD ACCOUNT · ALL ACCOUNT · LEAVE LIVE · SEND REACT · DASHBOARD · ACCESS KEY`
Admin keyboard: same, with `ADMIN PANEL` instead of `ACCESS KEY`, plus `BOT IMPORT · BOT EXPORT`.

## 📲 Login codes (fixed)
Phone login now works like the reference bot: numbers are normalised (`01712345678`, `+88001…`, Bangla digits…),
the client looks like a real phone, and if Telegram picks a delivery type a bot can never receive (app-only
verification / email setup) the bot **automatically asks for the next one (SMS / call)**. If you type no code for
~1 minute it escalates by itself (app → SMS → call), `/resend` or the Resend button also work, and the screen always
shows *where* the code was sent. **QR Login** and **Session String** need no code at all.

## ⚡ Speed engine
* **Live check in ~2-5 s:** all accounts are prepared in parallel and the first one that reaches the chat reports
  whether a live is running — no more waiting for every account one by one.
* **Join in parallel:** accounts enter the voice chat at the same time (`JOIN_CONCURRENCY`, default 12); a failed
  account is replaced automatically by the next one. Hand raise, leave, channel join and react are parallel too.
* **Warm start:** all saved accounts are connected (and call engines pre-started for the first 40) right after boot,
  so the very first live is as fast as the next ones (`WARM_CLIENTS=0` disables, `WARM_ENGINES_MAX=40`).
* **Speed shown to the user:** every card shows the measured time (link check, join time, total) — great for showing customers.

## 🛰️ Dashboard (Command Center)
Fleet · Voice Ops (hand raise / leave) · Health (session check) · Activity · Alerts · Live Monitor · Refresh —
with 24h incident sparkline (auto-rejoin, auto-mute, flood waits, dead sessions).

## 👑 Admin Panel
Generate Key · All Keys · Pending · All Users · Blocked · Find User · Broadcast · Stats · Settings ·
Live Sessions · Admins · Activity · Emoji Manager · Backup · Cleanup, plus: Quick Key (7d/30d/Lifetime), User Accounts,
Top Users, Pool Health (+remove dead), Server Info, Export/Import Accounts, Approve All, Users CSV, Free Memory, Clear Incidents.
Per user: Approve/Reject, **Shared +7d/+30d/♾**, Revoke Shared, Revoke Access, Block, Set Limit, Message, Delete.
Settings: Approval ON/OFF, Maintenance ON/OFF (+ text), Notify Admins, Welcome message, Support contact,
Shared per-join limit, **Max accounts per user**.
Access Key = shared-pool access for N days (or lifetime), N uses, optional per-join account limit, note.

## 💎 Premium emoji (no code editing)
**Admin Panel → Emoji Manager → All Emojis** → tap an emoji → send a Premium emoji → saved instantly.
*Button Slots* gives every button its own emoji. Stored in `DATA_DIR/emoji.json`.
(Bot owner needs Telegram Premium, or the bot needs Fragment usernames.)

## 🚀 Deploy on Railway
1. Push this folder to a **private** GitHub repo (never upload `.env`).
2. Railway → **New Project → Deploy from GitHub repo** (the `Dockerfile` is used automatically).
3. **Variables**: `BOT_TOKEN`, `OWNER_ID` (comma-separate several owners), `API_ID`, `API_HASH`,
   `DEV_CONTACT` (optional), `DATA_DIR=/data`
4. Add a **Volume** mounted at `/data` (otherwise accounts/users/keys are lost on every redeploy).
5. Deploy → logs should show `✅ FS VC JOINER Bot is running!`

### Moving from Render
Export accounts on Render (old bot) → **stop the Render service** (two copies of the same token/sessions conflict)
→ deploy on Railway → admin: ADD ACCOUNT → **IMPORT FILE**. Old accounts without an owner automatically
become the shared pool.

## 🧭 Commands
```
/start   /cancel   /panel   /genkey 30 1 5 Rahim   /approve id   /block id   /unblock id
/add id  /rm id    /admins  /raise   /leave   /emojiid
```
