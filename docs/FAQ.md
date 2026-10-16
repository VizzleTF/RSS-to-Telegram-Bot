# Frequently Asked Questions

### **Q**: Why some posts were missing? / Why did the bot respond to me so slowly?

**A**: Due to Telegram's restrictions, if too many messages are sent in a short period, the bot will get flood-controlled and have to wait for a certain time. The post stays in the outbox and is retried with backoff; it is dropped only after 10 failed attempts or 24 hours. **Avoid subscribing to too many feeds, <ins>especially in channels and groups</ins> (they have a much stricter flood control threshold).**

### **Q**: How to use the bot in my channel or group?

**A**: Send `/start` to the bot, tap 📣 Channels & groups → ➕ Channel or ➕ Group (📣 Connect a channel / 👥 Connect a group on the first start). Or add the bot to your channel or group by hand and send commands. In a channel, "Post Messages" permission is required. If you are an anonymous administrator of a group, the bot needs to be an administrator too (no permission needed) to verify your identity.

### **Q**: The command list in Telegram "Menu" is outdated!

**A**: The bot updates the command lists on start when they change. You see the list in the language of your Telegram app if a user of the bot has chosen that language, in English otherwise. A manager can send `/lang` and select a language again to refresh their own list.

### **Q**: How is the performance of the bot?

**A**: The bot is designed to be asynchronous, so it is lightweight and fast. Even if there are over 6000 feeds, the bot can still run on a single core VPS, with an incredibly low load average (~0.2) and approximate 350MB memory usage. The bot can still work fine in such a condition and its stability and usability will not be degraded.

### **Q**: It appears to have a slight memory leak problem...

**A**: It is not a "memory leakage" but a memory fragmentation issue of `glibc`'s `ptmalloc` and not a bug of the bot. It can only be observed on Linux or macOS. Refer to [this issue](https://github.com/kurtmckee/feedparser/issues/287) for possible workarounds. Note that the official Docker image contains some workarounds to get rid of the issue. If you deployed the official Docker image but still find some "memory leakage", please raise an issue.

### **Q**: Why do I still receive notifications even if I mute the subscription?

**A**: "Muted" notification is not aimed to disable the notifications, but to **make the notifications with no sound**. Due to the limitation of Telegram, disabling notifications completely on the sender side is not possible.

### **Q**: I want my bot to serve me only. What should I do?

**A**: Nothing: only `MANAGER` can use the bot by default (`MULTIUSER=0`). If you opened it to everyone, tap 🛠 Admin → 🔒 Make personal in the bot.\
You can still use the bot in your channels and groups: connect them from the `/start` menu. If you are an anonymous administrator of a group, read the next question.

### **Q**: I want my bot to serve the users/channels/groups I specify only. What should I do?

**A**: Keep the bot personal (the default, `MULTIUSER=0`), so guests cannot use it. When a guest writes to the bot, you get a request with ✅ Allow and 🚫 Block.\
To allow a certain user yourself, open 🛠 Admin → 👥 Users, or send `/user_info user_id` or `/user_info @username` to the bot, and promote them to "User".\
If you want to allow a certain channel/group to use the bot, you should promote both the channel/group itself and at least one of its administrators to "User". Only the promoted administrators can operate the bot in the channel/group.

### **Q**: Why did the bot pause the feeds of my channel/group?

**A**: The bot lost the permission to send messages there, or was removed. It pauses all feeds of that chat and sends you a message with buttons to add it back. When the rights are back, it offers ▶️ Resume all. The bot never leaves a chat on its own.

A closed or deleted forum topic pauses nothing: the post goes to General, and whoever connected the chat in the bot (or the manager) gets a notice.

### **Q**: My bot is not responding. I checked the log and saw Telethon complaining "Server sent a very new message with ID...", "Server replied with a wrong session ID...", or "Could not find a matching Constructor ID for the TLObject...".

**A:** Telethon is protecting you from potential attacks. For details, please refer to [Telethon FAQ](https://docs.telethon.dev/en/stable/quick-references/faq.html#what-does-server-sent-a-very-new-message-with-id-mean). If you believe that it is caused by misconfiguration instead of attacks, you may stop RSStT, delete the session file (`config/bot.session`), and restart it to solve the problem.
