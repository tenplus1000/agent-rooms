import unittest

from rooms.cli import mention_first


class MentionFirst(unittest.TestCase):
    def test_adds_mention_when_missing(self):
        self.assertEqual(mention_first("甲", "派工"), "@甲 派工")

    def test_keeps_text_that_already_starts_with_the_mention(self):
        self.assertEqual(mention_first("甲", "@甲 派工"), "@甲 派工")
        self.assertEqual(mention_first("甲", "  @甲\n派工"), "  @甲\n派工")

    def test_a_longer_name_with_the_same_start_is_not_the_mention(self):
        self.assertEqual(mention_first("甲", "@甲乙 看一下"), "@甲 @甲乙 看一下")


if __name__ == "__main__":
    unittest.main()
