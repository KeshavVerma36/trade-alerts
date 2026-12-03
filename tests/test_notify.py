import unittest
from unittest import mock

import helpers
from notify import Notifier


class NotifierTests(unittest.TestCase):
    def send(self, env, text="[ALERTS] BUY AAA x9\nStop loss 100.20"):
        with mock.patch("notify.urllib.request.urlopen") as urlopen, mock.patch("notify.subprocess.run") as run, mock.patch("notify.os.name", "nt"):
            Notifier(env).send(text)
        return urlopen, run

    def test_ntfy_and_desktop(self):
        urlopen, run = self.send({"NTFY_TOPIC": "my-topic"})
        req = urlopen.call_args[0][0]
        self.assertEqual(req.full_url, "https://ntfy.sh/my-topic")
        self.assertEqual(req.data, b"[ALERTS] BUY AAA x9\nStop loss 100.20")
        self.assertEqual(req.get_header("Title"), "[ALERTS] BUY AAA x9")
        env = run.call_args.kwargs["env"]
        self.assertEqual((env["ALERT_TITLE"], env["ALERT_BODY"]), ("[ALERTS] BUY AAA x9", "Stop loss 100.20"))

    def test_desktop_can_be_turned_off(self):
        urlopen, run = self.send({"DESKTOP_ALERTS": "0"})
        run.assert_not_called()
        urlopen.assert_not_called()

    def test_network_failure_is_swallowed(self):
        with mock.patch("notify.urllib.request.urlopen", side_effect=OSError("offline")):
            Notifier({"NTFY_TOPIC": "t", "DESKTOP_ALERTS": "0"}).send("hi")


if __name__ == "__main__":
    unittest.main()
