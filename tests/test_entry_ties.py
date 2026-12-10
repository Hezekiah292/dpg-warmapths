import unittest
from wpe3 import people, output, agents


class EntryTies(unittest.TestCase):
    def test_about_is_issuer_and_description_only(self):
        p = {"honorsAndAwards": [{"title": "Fellow Award", "issuer": "UCLA Anderson",
                                   "urn": "urn:li:1", "description": " https://x.y"}]}
        self.assertEqual(people.entries(p)[0]["about"], "UCLA Anderson")

    def test_page_links_match_the_entry_title(self):
        out = [{"link": "https://nyt.com/a", "title": "For Nathaniel Dorsky and Jerome Hiler, Film Is the Star"},
               {"link": "https://other.com", "title": "Something else entirely"}]
        title = "For Nathaniel Dorsky and Jerome Hiller, Film Is The Star"
        self.assertEqual(people.page_links(out, "Cameron McLain", title), ["https://nyt.com/a"])

    def test_short_titles_read_no_pages(self):
        out = [{"link": "https://a.com", "title": "Cum Laude"}]
        self.assertEqual(people.page_links(out, "Cameron McLain", "Cum Laude"), [])

    def test_entry_rows_write_without_role(self):
        p = {"type": "entry", "entry_kind": "paper", "title": "Empty Vessels", "target": "Cameron McLain",
             "quote": "A study of N. Dorsky and Jerome Hiler."}
        self.assertEqual(output.hook(p), "A study of N. Dorsky and Jerome Hiler.")
        self.assertIn("Empty Vessels", output.opener(p))
        self.assertEqual(output.strength(p), "strong")

    def test_agents_may_pull_subject_and_award_ties(self):
        self.assertIn("subject", agents.TIES)
        self.assertIn("award", agents.TIES)


class Refusals(unittest.TestCase):
    def test_switch_to(self):
        from wpe3 import engine
        self.assertEqual(engine.switch_to(engine.DUCKDUCKGO, {"queryParams": {"q": "a b"}}),
                         (engine.GOOGLE, {"body": {"query": "a b"}}))
        self.assertEqual(engine.switch_to(engine.AI_MODE, {"queryParams": {"q": "x"}})[0], engine.AI_OVERVIEW)
        self.assertEqual(engine.switch_to(engine.PAGE, {"body": {"url": "u"}})[0], engine.PAGE_2)
        self.assertIsNone(engine.switch_to(engine.PAGE_2, {"body": {"url": "u"}}))
