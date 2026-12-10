import unittest

from wpe3 import people

PROFILE = {
    "linkedinUrl": "https://www.linkedin.com/in/paulkudlow", "firstName": "Paul", "lastName": "Kudlow",
    "receivedRecommendations": [{"givenBy": "Marc Chodorow", "givenAt": "January 9, 2020",
                                 "givenByLink": "https://www.linkedin.com/in/marc-chodorow-853393",
                                 "description": "Paul is a great builder. He ships."}],
    "givenRecommendations": [{"givenTo": "Hing W.", "givenToLink": "https://www.linkedin.com/in/hing-w-202044209",
                              "description": "Hing leads well."}],
    "publications": [{"title": "Paper X", "publishedAt": "Journal Y · Nov 7, 2019",
                      "publishedDate": {"year": 2019}}],
    "patents": [{"title": "Method Z", "number": "US 8600826"}],
    "projects": [{"title": "Project P"}],
    "honorsAndAwards": [{"title": "Award A"}],
}


class Step2Profile(unittest.TestCase):
    def test_first_last_and_current_company_links(self):
        output = {"data": {"firstName": "Paul", "lastName": "Kudlow", "currentPosition": [
            {"companyName": "TrendMD", "companyUrl": "https://www.linkedin.com/company/trendmd"}]}}
        self.assertEqual(people.first_last_companies(output),
                         ("Paul", "Kudlow", ["https://www.linkedin.com/company/trendmd"]))
        self.assertIsNone(people.first_last_companies({"error": "none"}))

    def test_only_the_targets_own_profile_is_read(self):
        other = {"linkedinUrl": "https://www.linkedin.com/in/paul-kudlow-999"}
        self.assertIs(people.own_profile([other, PROFILE], "https://www.linkedin.com/in/paulkudlow/"), PROFILE)
        self.assertIsNone(people.own_profile([other], "https://www.linkedin.com/in/paulkudlow"))


class Step3People(unittest.TestCase):
    def test_recommendations_name_link_and_quote_straight_from_the_reply(self):
        recs = people.recommendations(PROFILE)
        self.assertEqual((recs[0]["name"], recs[0]["link"], recs[0]["quote"], recs[0]["wrote"]),
                         ("Marc Chodorow", "https://www.linkedin.com/in/marc-chodorow-853393",
                          "Paul is a great builder. He ships.", "person"))
        self.assertEqual((recs[1]["name"], recs[1]["wrote"]), ("Hing W.", "target"))
        self.assertIn("Marc Chodorow", recs[0]["around"])

    def test_entries_are_papers_patents_projects_and_awards(self):
        found = people.entries(PROFILE)
        self.assertEqual([e["kind"] for e in found], ["paper", "patent", "project", "award"])
        self.assertEqual(found[0], {"kind": "paper", "title": "Paper X", "about": "", "journal": "Journal Y",
                                    "year": "2019", "number": ""})
        self.assertEqual(found[1]["number"], "US 8600826")

    def test_names_come_from_structured_lists(self):
        output = {"results": [{"authors": ["Jane Doe", {"name": "John Roe", "domain": "roe.com"}],
                               "inventors": "Ann Lee; Bo Chen", "team": ["Cy Young"]}]}
        found = {(h["found"], h["field"]) for h in people.listed_names(output, "Paul Kudlow")}
        self.assertEqual(found, {("Jane Doe", "author"), ("John Roe", "author"), ("Ann Lee", "inventor"),
                                 ("Bo Chen", "inventor"), ("Cy Young", "team")})
        self.assertEqual([h["size"] for h in people.listed_names(output, "Paul Kudlow") if h["field"] == "author"], [2, 2])
        self.assertEqual([h["domain"] for h in people.listed_names(output, "Paul Kudlow") if h["found"] == "John Roe"], ["roe.com"])

    def test_names_come_from_labelled_lists_and_co_founded_with(self):
        output = {"answer": "Authors: Roger S. McIntyre, Jane Doe and John Roe. The study ran in 2019.\n"
                            "Inventors: Ann Lee\nPaul Kudlow co-founded Acme Bio with Cy Young in 2015."}
        found = [(h["found"], h["field"], h["company"]) for h in people.listed_names(output, "Paul Kudlow")]
        self.assertEqual(found, [("Roger S. McIntyre", "author", ""), ("Jane Doe", "author", ""),
                                 ("John Roe", "author", ""), ("Ann Lee", "inventor", ""),
                                 ("Cy Young", "cofounder", "Acme Bio")])

    def test_co_founded_with_counts_only_when_the_target_did_the_co_founding(self):
        output = {"a": "Bill Gates co-founded Microsoft with Paul Allen. Paul Kudlow was there.",
                  "b": "He co-founded Acme with Cy Young."}
        self.assertEqual(people.listed_names(output, "Paul Kudlow"), [])
        kept = people.listed_names({"a": "In 2014 Paul Kudlow co-founded with Roger S. McIntyre."}, "Paul Kudlow")
        self.assertEqual([(h["found"], h["company"]) for h in kept], [("Roger S. McIntyre", "")])

    def test_a_cut_name_is_dropped_never_completed(self):
        found = people.listed_names({"snippet": "Authors: Jane Doe, John Smi…"}, "Paul Kudlow")
        self.assertEqual([(h["found"], h["size"]) for h in found], [("Jane Doe", 0)])
        dots = people.listed_names({"snippet": "Authors: Jane Doe, John Smi..."}, "Paul Kudlow")
        self.assertEqual([h["found"] for h in dots], ["Jane Doe"])
        long_list = "Authors: " + ", ".join(["Jane Doe"] * 40)
        at_limit = people.listed_names({"snippet": long_list}, "Paul Kudlow")
        self.assertTrue(all(h["found"] == "Jane Doe" and h["size"] == 0 for h in at_limit))
        in_list = people.listed_names({"authors": ["Jane Doe", "John Smi…"]}, "Paul Kudlow")
        self.assertEqual([(h["found"], h["size"]) for h in in_list], [("Jane Doe", 0)])

    def test_a_list_with_et_al_has_no_known_size(self):
        for output in ({"snippet": "Authors: Jane Doe, John Roe et al."}, {"authors": ["Jane Doe", "John Roe", "et al."]},
                       {"authors": "Jane Doe, John Roe and others"}):
            found = people.listed_names(output, "Paul Kudlow")
            self.assertEqual([(h["found"], h["size"]) for h in found], [("Jane Doe", 0), ("John Roe", 0)])

    def test_each_name_comes_with_the_item_or_text_it_sits_in_and_its_company(self):
        output = {"results": [{"title": "Paper X", "authors": ["Jane Doe"]},
                              {"title": "Acme", "team": [{"name": "Cy Young", "company": "Acme Bio"}]}]}
        jane, cy = people.listed_names(output, "Paul Kudlow")
        self.assertIn("Paper X", jane["around"])
        self.assertNotIn("Acme", jane["around"])
        self.assertEqual((cy["company"], jane["company"]), ("Acme Bio", ""))

    def test_a_labelled_list_comes_with_its_result_item_too(self):
        output = {"organic_results": [{"title": "Paper X", "description": "Authors: Jane Doe, John Roe"}]}
        jane = people.listed_names(output, "Paul Kudlow")[0]
        self.assertIn("Paper X", jane["around"])
        self.assertEqual(people.listed_names("Authors: Jane Doe", "Paul Kudlow")[0]["around"], "Authors: Jane Doe")

    def test_names_in_free_text_are_not_taken(self):
        output = {"snippet": "Paul Kudlow spoke with Jane Doe and John Roe at the panel."}
        self.assertEqual(people.listed_names(output, "Paul Kudlow"), [])


if __name__ == "__main__":
    unittest.main()
