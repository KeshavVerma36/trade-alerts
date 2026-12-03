import logging
import os
import subprocess
import urllib.parse
import urllib.request

log = logging.getLogger("notify")

TOAST = r"""
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null
$x = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02)
$t = $x.GetElementsByTagName('text')
$t.Item(0).AppendChild($x.CreateTextNode($env:ALERT_TITLE)) > $null
$t.Item(1).AppendChild($x.CreateTextNode($env:ALERT_BODY)) > $null
$app = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($app).Show([Windows.UI.Notifications.ToastNotification]::new($x))
"""


class Notifier:
    def __init__(self, env=None):
        env = os.environ if env is None else env
        self.ntfy = env.get("NTFY_TOPIC", "")
        self.desktop = env.get("DESKTOP_ALERTS", "1") == "1" and os.name == "nt"
        self.tg_token = env.get("TELEGRAM_BOT_TOKEN", "")
        self.tg_chat = env.get("TELEGRAM_CHAT_ID", "")

    def send(self, text):
        title, _, body = text.partition("\n")
        if self.ntfy:
            self.post(
                f"https://ntfy.sh/{self.ntfy}",
                text.encode(),
                {"Title": title.encode("ascii", "ignore").decode(), "Priority": "high"},
            )
        if self.desktop:
            self.toast(title, body or title)
        if self.tg_token and self.tg_chat:
            data = urllib.parse.urlencode({"chat_id": self.tg_chat, "text": text}).encode()
            self.post(f"https://api.telegram.org/bot{self.tg_token}/sendMessage", data, {})

    def post(self, url, data, headers):
        try:
            urllib.request.urlopen(urllib.request.Request(url, data=data, headers=headers), timeout=10).read()
        except Exception as e:
            log.warning("alert to %s failed: %s", url.split("/")[2], e)

    def toast(self, title, body):
        try:
            subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", TOAST],
                env={**os.environ, "ALERT_TITLE": title, "ALERT_BODY": body},
                capture_output=True,
                timeout=20,
            )
        except Exception as e:
            log.warning("desktop alert failed: %s", e)
