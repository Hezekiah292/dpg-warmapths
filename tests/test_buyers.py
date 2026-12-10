import csv
import json
import os
import tempfile
import unittest

from openpyxl import Workbook, load_workbook

from tests import test_output
from wpe3 import buyers, names, output, people


def write(rows, ending):
    path = os.path.join(tempfile.mkdtemp(), "buyers" + ending)
    if ending == ".json":
        with open(path, "w") as f:
            json.dump(rows, f)
        return path
    heads = list(dict.fromkeys(k for r in rows for k in r))
    if ending == ".csv":
        with open(path, "w", newline="") as f:
            w = csv.DictWriter(f, heads)
            w.writeheader()
            w.writerows(rows)
        return path
    book = Workbook()
    book.active.append(heads)
    for r in rows:
        book.active.append([r.get(h, "") for h in heads])
    book.save(path)
    return path


ROWS = [{"First Name": "Jane", "Last Name": "Doe", "Company Name": "Acme Corp", "Job Title": "VP Sales",
         "LinkedIn URL": "linkedin.com/in/janedoe?trk=x", "Industry": "Retail", "Notes": "met at NRF"},
        {"Full Name": "Dr. Sam Lee, PhD", "Company Name": "Acme Corp", "Job Title": "CIO",
         "LinkedIn URL": "https://www.linkedin.com/in/samlee", "Industry": "Retail"},
        {"Full Name": "Ann Poe", "Company Name": "Beta Ltd", "LinkedIn URL": "https://www.linkedin.com/in/annpoe"},
        {"Full Name": "Ann Again", "Company Name": "Beta Ltd", "LinkedIn URL": "https://www.linkedin.com/in/AnnPoe/"},
        {"Full Name": "No Company", "LinkedIn URL": "https://www.linkedin.com/in/nocompany"}]


class BuyerList(unittest.TestCase):
    def test_json_csv_and_xlsx_give_the_same_decision_makers(self):
        for ending in (".json", ".csv", ".xlsx"):
            clean, refused = buyers.load(write(ROWS, ending))
            self.assertEqual([(t["name"], t["firm"], t["role"], t["linkedin"]) for t in clean], [
                ("Jane Doe", "Acme Corp", "VP Sales", "https://linkedin.com/in/janedoe"),
                ("Sam Lee", "Acme Corp", "CIO", "https://www.linkedin.com/in/samlee"),
                ("Ann Poe", "Beta Ltd", "", "https://www.linkedin.com/in/annpoe")], ending)
            self.assertEqual(clean[0]["extra"], {"Industry": "Retail", "Notes": "met at NRF"})
            self.assertEqual([(r["row"]["name"], r["refused"]) for r in refused],
                             [("Ann Again", "the same LinkedIn link is earlier in the list"),
                              ("No Company", "empty field")])

    def test_a_file_that_is_not_json_csv_or_xlsx_is_refused(self):
        with self.assertRaises(ValueError):
            buyers.load(write(ROWS, ".json")[:-5] + ".pdf")

    def test_names_are_tidied_before_they_are_checked(self):
        self.assertEqual(names.tidy_name("Dr. Jane Doe, PhD (she/her)"), "Jane Doe")
        self.assertEqual(names.tidy_name("Doe, Jane"), "Jane Doe")
        self.assertEqual(names.tidy_name("Jane Doe, VP Sales"), "Jane Doe")
        self.assertEqual(names.tidy_name("Jim Poe, Jr."), "Jim Poe Jr.")
        self.assertEqual(names.tidy_link("www.linkedin.com/in/x?trk=1#a"), "https://www.linkedin.com/in/x")


class WorkHistory(unittest.TestCase):
    def test_the_jobs_come_from_the_profile_as_written_newest_first_at_most_12(self):
        profile = {"experience": [{"companyName": "Acme", "position": "CIO", "duration": "2020 - Present"},
                                  {"company": "Beta", "title": "IT lead", "startDate": {"year": 2015},
                                   "endDate": {"year": 2020}},
                                  {"position": "no company"}, "junk"] +
                                 [{"companyName": "C%d" % i} for i in range(20)]}
        jobs = people.work_history(profile)
        self.assertEqual(jobs[:2], [{"company": "Acme", "title": "CIO", "dates": "2020 - Present"},
                                    {"company": "Beta", "title": "IT lead", "dates": "2015 - 2020"}])
        self.assertEqual(len(jobs), people.WORK_HISTORY)
        self.assertEqual(people.work_history(None), [])


def passed(name, target, firm, strength="strong", link="https://www.linkedin.com/in/x"):
    return test_output.passed(name, link, strength, target=target, firm=firm, target_role="CIO",
                              target_linkedin="https://www.linkedin.com/in/" + target.lower().replace(" ", ""))


class ByCompany(unittest.TestCase):
    def test_rows_follow_the_buyer_lists_company_order_carry_its_columns_and_each_company_is_summed_up(self):
        targets = [{"name": "Zed Ray", "firm": "Beta Ltd", "role": "CIO", "linkedin": "", "extra": {"Tier": "A"}},
                   {"name": "Sam Lee", "firm": "Acme Corp", "role": "CIO", "linkedin": "", "extra": {"Tier": "B",
                                                                                                       "rank": 7}},
                   {"name": "Ann Poe", "firm": "Beta Ltd", "role": "CTO", "linkedin": "", "extra": {"Tier": "A"}}]
        warm = [passed("P1", "Sam Lee", "Acme Corp"), passed("P2", "Ann Poe", "Beta Ltd", "weak"),
                passed("P3", "Zed Ray", "Beta Ltd")]
        extras = [passed("P4", "Sam Lee", "Acme Corp", link="")]
        path = os.path.join(tempfile.mkdtemp(), "warm_paths.xlsx")
        output.write_sheet(path, warm, extras, [], targets)
        book = load_workbook(path)
        self.assertEqual(book.sheetnames, ["Warm paths", "Extras", "Dropped", "By company"])
        rows = [list(r) for r in book["Warm paths"].iter_rows(values_only=True)]
        self.assertEqual(rows[0], output.COLUMNS + ["Tier", "input: rank"])
        table = [dict(zip(rows[0], r)) for r in rows[1:]]
        self.assertEqual([(r["company"], r["decision_maker"], r["person"], r["Tier"]) for r in table],
                         [("Beta Ltd", "Zed Ray", "P3", "A"), ("Beta Ltd", "Ann Poe", "P2", "A"),
                          ("Acme Corp", "Sam Lee", "P1", "B")])
        self.assertEqual(table[2]["input: rank"], 7)
        self.assertEqual(table[0]["role"], "CIO")
        summary = [list(r) for r in book["By company"].iter_rows(values_only=True)]
        self.assertEqual(summary[0], output.COMPANY_COLUMNS)
        self.assertEqual(summary[1:], [["Beta Ltd", 2, 2, 1, 0, 1, 0, None], ["Acme Corp", 1, 1, 1, 0, 0, 1, None]])

    def test_a_decision_maker_with_no_warm_path_is_named_in_the_company_row(self):
        targets = [{"name": "Sam Lee", "firm": "Acme Corp", "role": "", "linkedin": "", "extra": {}},
                   {"name": "Bo Chen", "firm": "Acme Corp", "role": "", "linkedin": "", "extra": {}}]
        path = os.path.join(tempfile.mkdtemp(), "warm_paths.xlsx")
        output.write_sheet(path, [passed("P1", "Sam Lee", "Acme Corp")], [], [], targets)
        summary = [list(r) for r in load_workbook(path)["By company"].iter_rows(values_only=True)]
        self.assertEqual(summary[1], ["Acme Corp", 2, 1, 1, 0, 0, 0, "Bo Chen"])


if __name__ == "__main__":
    unittest.main()
