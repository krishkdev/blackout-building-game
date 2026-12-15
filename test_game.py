import unittest
from unittest.mock import Mock, patch
import blackout_game as game


class Mechanics(unittest.TestCase):
    def setUp(self):
        self.g = game.Game()
        self.g.audio = Mock()
        self.g.begin_round(game.time.monotonic())

    def test_sneak_and_cooldown(self):
        g = self.g
        target = game.bfs_step(g.player, game.EXIT)
        direction = next(k for k, (r, c) in game.DIRECTIONS.items()
                         if (g.player[0]+r, g.player[1]+c) == target)
        self.assertTrue(g.move(direction, True))
        self.assertEqual(g.noise, 0.22)
        self.assertFalse(g.move(direction))
        self.assertEqual(g.player, target)

    def test_terminal_states(self):
        for pos, elapsed, outcome in [(game.EXIT, 1, "won"), (self.g.hunter, 1, "caught"),
                                      (game.START, game.ROUND_SECONDS, "timeout")]:
            self.g.begin_round(10)
            self.g.player = pos
            self.g.check_outcome(10 + elapsed)
            self.assertEqual(self.g.phase, outcome)
            self.assertFalse(self.g.move("up"))

    def test_delivery(self):
        with patch.object(game.time, "monotonic", return_value=1.25):
            self.g.record_delivery(1, None)
            self.g.record_delivery(1, 204)
        metrics = self.g.snapshot()["metrics"]
        self.assertEqual((metrics["failed"], metrics["acknowledged"], metrics["post_ms"]), (1, 1, 250))
