import subprocess
import unittest
from unittest.mock import Mock, patch

from yuandianome import supervisor


@patch.object(supervisor.signal, "SIGKILL", 9, create=True)
class SupervisorTest(unittest.TestCase):
    @patch.object(supervisor, "signal_group")
    @patch.object(supervisor.subprocess, "Popen")
    def test_restart_and_cleanup(self, launch, send):
        child = launch.return_value
        child.pid = 123
        child.poll.return_value = 1
        child.returncode = 1
        stop = Mock()
        stop.is_set.return_value = False
        stop.wait.side_effect = [False] * 6 + [True]
        supervisor.supervise("config", stop)
        self.assertEqual([call.args[0] for call in stop.wait.call_args_list], [1, 2, 4, 8, 16, 30, 30])
        self.assertEqual(send.call_count, 7)
        self.assertTrue(launch.call_args.kwargs["start_new_session"])

    @patch.object(supervisor, "signal_group")
    @patch.object(supervisor.subprocess, "Popen")
    def test_stop_timeout_does_not_restart(self, launch, send):
        child = launch.return_value
        child.poll.return_value = None
        child.wait.side_effect = [subprocess.TimeoutExpired("run", 15), -9]
        stop = Mock()
        stop.is_set.side_effect = [False, True]
        stop.wait.return_value = True
        supervisor.supervise("config", stop)
        launch.assert_called_once()
        self.assertEqual(child.wait.call_count, 2)
        self.assertEqual(send.call_args_list[0].args[1], supervisor.signal.SIGTERM)
        self.assertEqual(send.call_args.args[1], supervisor.signal.SIGKILL)
