# 🤖 BA VC JOINER — Railway Edition

Telegram Live VC & Channel Joiner Bot — এখন **Access Key + Approval + Admin Panel** সহ।

## ✨ নতুন যা যা আছে
- 🔑 **Access Key গেট** — `/start` চাপলে বড় Welcome মেসেজ আসে, **একদম নিচে ইউজারের Username**, আর Key চায়
- ✅ **Approval সিস্টেম** — Key দিলে Admin/Owner-এর কাছে ✅ Approve / ❌ Reject / 🚫 Block কার্ড যায়
- 👑 **Admin Panel** (`ADMIN PANEL` বাটন বা `/panel`):
  Generate Key • All Keys • Pending • All Users • Blocked • Find User • Broadcast • Stats •
  Settings (Key/Approval/Maintenance ON-OFF, Welcome মেসেজ এডিট, Support, Default Limit) •
  Live Sessions • Admins • Activity • Backup • Cleanup
- ⚡ Key-তে: মেয়াদ (1/7/30/90 দিন/Lifetime), কতজন ব্যবহার করবে, Account limit, Skip-approval, Note
- ⏳ ইউজার ম্যানেজ: মেয়াদ বাড়ানো, Revoke, Block, Account limit, সরাসরি মেসেজ
- 💎 **প্রতিটি বাটনে Premium Emoji** — `bot.py`-এর `CUSTOM_EMOJI_IDS`-এ quote-এর ভিতর ID বসান
- 🔒 সাধারণ ইউজার শুধু `JOIN LIVE`, `JOIN CH/GRP`, `MY PLAN`, `SUPPORT` দেখে; Account/Admin/Import/Export শুধু Owner/Admin-এর

## 🚀 Railway-তে Deploy
1. এই ফোল্ডার GitHub-এ **Private repo** হিসেবে আপলোড করুন (`.env` আপলোড করবেন না)
2. Railway → **New Project → Deploy from GitHub repo** (Dockerfile থাকলে Railway নিজেই সেটা দিয়ে build করে)
3. **Variables** ট্যাবে দিন: `BOT_TOKEN`, `OWNER_ID`, `API_ID`, `API_HASH`, `DEV_CONTACT`, `DATA_DIR=/data`
4. **Volume** যোগ করুন (Service → Settings/Right-click → Volume), Mount Path: `/data`
   > Volume না দিলে প্রতিটি redeploy-তে accounts/users/keys মুছে যাবে!
5. Deploy → Logs-এ `✅ BA VC JOINER Bot is running!` দেখলে চালু

### Render থেকে মাইগ্রেশন
1. **Render-এ** বটে `📤 BOT EXPORT` চেপে accounts `.json` ফাইল নামিয়ে রাখুন
2. **Render সার্ভিস Stop/Delete করুন** (একই token/session দুই জায়গায় চললে conflict ও AuthKeyDuplicated হয়)
3. Railway-তে Deploy হলে বটে `📥 BOT IMPORT` দিয়ে ফাইলটি দিন
4. Render-এর cron-job.org জব বন্ধ করুন — Railway-তে দরকার নেই

## 💎 Premium Emoji বসানোর নিয়ম
1. বটে `/emojiid` লিখে স্পেস দিয়ে Premium emoji পাঠান → ID পাবেন
2. `bot.py` খুলে `CUSTOM_EMOJI_IDS` এ বসান:
   ```python
   "join_live": "5368324170671202286",
   "approve":   "5373123633415723713",
   ```
3. ফাঁকা `""` থাকলে সাধারণ emoji দেখাবে। ID ভুল হলে বট নিজেই সব Premium emoji বন্ধ করে চলতে থাকবে।
4. বিকল্প: Railway Variable `EMOJI_JOIN_LIVE=...` (কোডের চেয়ে অগ্রাধিকার)।
5. দরকার: বট ওনারের Telegram Premium।

Welcome মেসেজেও Premium emoji চাইলে: Admin Panel → Settings → Welcome Msg → Premium emoji সহ মেসেজ পাঠান।

## 🧭 কমান্ড
```
/start            মেইন মেনু / Access Key গেট
/panel            Admin Panel
/genkey 30 1 5 Rahim   → ৩০ দিন, ১ বার ব্যবহার, ৫টা key, নোট
/approve id  /block id  /unblock id
/add id  /rm id  /admins   (Owner)
/raise  /leave  /cancel  /emojiid
```

## ⚙️ Settings (Admin Panel → Settings)
| Toggle | কাজ |
|---|---|
| Access Key | OFF করলে Key ছাড়াই `Request Access` বাটনে রিকোয়েস্ট |
| Approval | OFF করলে Key দিলেই সরাসরি Access |
| Maintenance | ON করলে ইউজাররা "Server work in progress" দেখে |
| Notify Admins | নতুন রিকোয়েস্টে Owner/Admin-কে কার্ড পাঠানো |

দুটোই OFF করলে `/start` চাপলেই সবাই Access পাবে।
