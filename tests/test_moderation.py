import os, sys, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from moderation import Moderator, find_links, host_of


def chk(text, ents=None, words=(), domains=(), m=None, user=1, now=1000.0):
    m = m or Moderator()
    return (m or Moderator()).check(1, user, text, ents, words, domains, now=now)


class Words(unittest.TestCase):
    def test_plain_banned(self):
        self.assertEqual(chk("ты мудак").kind, "banned_word")

    def test_yo_and_case(self):
        self.assertEqual(chk("МУДАК!!!").kind, "banned_word")

    def test_latin_lookalikes(self):
        self.assertEqual(chk("ты мyдak").kind, "banned_word")

    def test_spaced_letters(self):
        self.assertEqual(chk("м у д а к").kind, "banned_word")
        self.assertEqual(chk("м.у.д.а.к").kind, "banned_word")

    def test_stretched(self):
        self.assertEqual(chk("мудааааак").kind, "banned_word")

    def test_zero_width_inside_word(self):
        self.assertEqual(chk("му​дак").kind, "banned_char")

    def test_custom_word_prefix(self):
        self.assertEqual(chk("всем привет, домашка сложная", words=["домашк"]).kind, "banned_word")

    def test_custom_phrase(self):
        self.assertEqual(chk("это Плохая Фраза тут", words=["плохая фраза"]).kind, "banned_word")

    def test_no_false_positives(self):
        for t in ["Привет, как дела?", "небанальный вопрос", "сегодня будет хутор и ухо", "Скоро экзамен, кто готовился?",
                  "я и в магазин пошёл", "т.е. это работает", "Купил 3 книги за 100р", "Hello world, nice to meet you"]:
            self.assertIsNone(chk(t), t)


class Links(unittest.TestCase):
    def test_http(self):
        v = chk("зайди на https://spam.example.com/x?y=1")
        self.assertEqual((v.kind, v.detail), ("link", "spam.example.com"))

    def test_bare_domain(self):
        self.assertEqual(chk("заходи на casino-win.ru").kind, "link")

    def test_tme(self):
        self.assertEqual(chk("наш канал t.me/spamchannel").kind, "link")

    def test_text_link_entity(self):
        self.assertEqual(chk("жми сюда", [{"type": "text_link", "offset": 0, "length": 8, "url": "https://evil.io/a"}]).kind, "link")

    def test_url_entity_utf16(self):
        text = "😀 вот evil.ru ок"
        off = len("😀 вот ".encode("utf-16-le")) // 2
        self.assertEqual(chk(text, [{"type": "url", "offset": off, "length": 7}]).detail, "evil.ru")

    def test_whitelist(self):
        self.assertIsNone(chk("исходники https://github.com/a/b", domains=["github.com"]))
        self.assertIsNone(chk("docs.github.com/x", domains=["github.com"]))
        self.assertEqual(chk("https://notgithub.com", domains=["github.com"]).kind, "link")

    def test_email_not_link(self):
        self.assertIsNone(chk("пишите на ivan@mail.ru"))

    def test_hosts(self):
        self.assertEqual(host_of("https://www.Site.ru:8080/a"), "site.ru")
        self.assertEqual(find_links("a.com и b.com", []), ["a.com", "b.com"])


class Chars(unittest.TestCase):
    def test_bidi(self):
        self.assertEqual(chk("текст‮абв").kind, "banned_char")

    def test_cjk_arabic(self):
        self.assertEqual(chk("你好").kind, "banned_char")
        self.assertEqual(chk("مرحبا").kind, "banned_char")

    def test_emoji_zwj_ok(self):
        self.assertIsNone(chk("👨‍👩‍👧 семья"))


class Spam(unittest.TestCase):
    def test_phrase(self):
        self.assertEqual(chk("Быстрый заработок на дому, пиши в лс").kind, "spam")
        self.assertEqual(chk("лучшее КАЗИНО тут").kind, "spam")

    def test_caps(self):
        self.assertEqual(chk("ВСЕМ СРОЧНО ЗАЙДИТЕ СЮДА ПОЖАЛУЙСТА").detail, "КАПС")
        self.assertIsNone(chk("ОК"))

    def test_mentions(self):
        ents = [{"type": "mention", "offset": i * 3, "length": 2} for i in range(5)]
        self.assertEqual(chk("@a @b @c @d @e", ents).kind, "spam")

    def test_duplicates(self):
        m = Moderator()
        r = [chk("купите наш классный товар сейчас", m=m, now=1000 + i) for i in range(3)]
        self.assertEqual([x.kind if x else None for x in r], [None, None, "spam"])

    def test_duplicates_expire(self):
        m = Moderator()
        r = [chk("один и тот же длинный текст", m=m, now=1000 + i * 40) for i in range(3)]
        self.assertTrue(all(x is None for x in r))

    def test_flood(self):
        m = Moderator(flood_max=5, flood_window=10)
        r = [chk(f"сообщение {i}", m=m, now=1000 + i * 0.5) for i in range(8)]
        self.assertEqual([x is not None for x in r], [False] * 5 + [True] * 3)
        self.assertEqual(r[5].kind, "flood")

    def test_flood_other_user_independent(self):
        m = Moderator(flood_max=2, flood_window=10)
        for i in range(3):
            chk("a" * (i + 1), m=m, user=1, now=1000 + i)
        self.assertIsNone(chk("привет", m=m, user=2, now=1004))

    def test_dry_run_has_no_side_effects(self):
        m = Moderator(flood_max=1)
        for _ in range(5):
            self.assertIsNone(m.check(1, 1, "привет", [], (), (), now=1000.0, record=False))
        self.assertIsNone(chk("привет", m=m, now=1000.0))


if __name__ == "__main__":
    unittest.main()
