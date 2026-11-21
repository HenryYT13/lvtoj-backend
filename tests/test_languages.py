"""Tests for the centralized language registry, judge worker execution, and special modes."""

import os
import sys
import unittest

from fastapi.testclient import TestClient

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
JUDGE_DIR = os.path.join(BACKEND_DIR, "judge-worker")
if JUDGE_DIR not in sys.path:
    sys.path.insert(0, JUDGE_DIR)

import judge_languages  # noqa: E402
import judge_server  # noqa: E402
from app import languages as app_languages  # noqa: E402
from app.auth import create_access_token, hash_password  # noqa: E402
from app.database import SessionLocal  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Problem, TestCase, User  # noqa: E402


EXPECTED_DISPLAY_NAMES = {
    "c": "C",
    "cpp_themis": "C++ (Themis)",
    "cpp03": "C++03",
    "cpp11": "C++11",
    "cpp14": "C++14",
    "cpp17": "C++17",
    "cpp20": "C++20",
    "c11": "C11",
    "go": "Go",
    "java25": "Java 25",
    "java8": "Java 8",
    "kotlin": "Kotlin",
    "output_only": "Output Only",
    "pascal": "Pascal",
    "pascal_themis": "Pascal (Themis)",
    "pypy2": "PyPy 2",
    "pypy3": "PyPy 3",
    "python2": "Python 2",
    "python3": "Python 3",
    "rust": "Rust",
    "scratch": "Scratch",
    "text": "TEXT",
}


HELLO_PROGRAMS = {
    "c": '#include <stdio.h>\nint main(void){long long a,b;if(scanf("%lld %lld",&a,&b)==2)printf("%lld\\n",a+b);return 0;}\n',
    "c11": '#include <stdio.h>\nint main(void){_Static_assert(1,"c11");long long a,b;if(scanf("%lld %lld",&a,&b)==2)printf("%lld\\n",a+b);return 0;}\n',
    "cpp03": '#include <iostream>\nint main(){long long a,b;if(std::cin>>a>>b)std::cout<<a+b<<"\\n";return 0;}\n',
    "cpp11": '#include <iostream>\nint main(){auto add=[](long long x,long long y){return x+y;};long long a,b;if(std::cin>>a>>b)std::cout<<add(a,b)<<"\\n";return 0;}\n',
    "cpp14": '#include <iostream>\nint main(){auto add=[](auto x,auto y){return x+y;};long long a,b;if(std::cin>>a>>b)std::cout<<add(a,b)<<"\\n";return 0;}\n',
    "cpp17": '#include <iostream>\nint main(){long long a,b;if(std::cin>>a>>b)std::cout<<a+b<<"\\n";return 0;}\n',
    "cpp20": '#include <iostream>\n#include <ranges>\nint main(){long long a,b;if(std::cin>>a>>b)std::cout<<a+b<<"\\n";return 0;}\n',
    "cpp_themis": '#include <iostream>\nint main(){long long a,b;if(std::cin>>a>>b)std::cout<<a+b<<"\\n";return 0;}\n',
    "python3": 'import sys\na, b = map(int, sys.stdin.read().split())\nprint(a + b)\n',
    "python2": 'import sys\na, b = map(int, sys.stdin.read().split())\nprint a + b\n',
    "pypy3": 'import sys\na, b = map(int, sys.stdin.read().split())\nprint(a + b)\n',
    "pypy2": 'import sys\na, b = map(int, sys.stdin.read().split())\nprint a + b\n',
    "go": 'package main\nimport "fmt"\nfunc main(){var a,b int64;fmt.Scan(&a,&b);fmt.Println(a+b)}\n',
    "java8": 'import java.util.*;\npublic class Main{public static void main(String[] args){Scanner s=new Scanner(System.in);System.out.println(s.nextLong()+s.nextLong());}}\n',
    "java25": 'import java.util.*;\npublic class Main{public static void main(String[] args){Scanner s=new Scanner(System.in);System.out.println(s.nextLong()+s.nextLong());}}\n',
    "kotlin": 'import java.util.Scanner\nfun main(){val s=Scanner(System.`in`);println(s.nextLong()+s.nextLong())}\n',
    "rust": 'use std::io::{self,Read};fn main(){let mut s=String::new();io::stdin().read_to_string(&mut s).unwrap();let v:Vec<i64>=s.split_whitespace().map(|x|x.parse().unwrap()).collect();println!("{}",v[0]+v[1]);}\n',
    "pascal": 'program Sum; var a, b: Int64; begin ReadLn(a, b); WriteLn(a + b); end.\n',
    "pascal_themis": 'program Sum; var a, b: Int64; begin ReadLn(a, b); WriteLn(a + b); end.\n',
}


class TestLanguages(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.judge_client = TestClient(judge_server.app)
        cls.api_client = TestClient(app)

        db = SessionLocal()
        try:
            u = db.query(User).filter_by(username="langtester").first()
            if not u:
                u = User(username="langtester", password_hash=hash_password("pass1234"), role="student", is_approved=True)
                db.add(u)
                db.commit()
                db.refresh(u)
            cls.token = create_access_token(u)

            p = db.query(Problem).filter_by(code="LANGTEST01").first()
            if not p:
                p = Problem(
                    code="LANGTEST01",
                    title="Language Test Sum",
                    statement_md="Compute a + b",
                    difficulty="easy",
                    is_public=True,
                    time_limit_ms=1000,
                    memory_limit_mb=256,
                )
                p.test_cases = [TestCase(input_data="3 4\n", expected_output="7\n", is_sample=True, order_index=0)]
                db.add(p)
                db.commit()
                db.refresh(p)
            cls.problem_id = p.id
        finally:
            db.close()

    def test_registry_has_all_22_languages_in_sync(self):
        self.assertEqual(len(app_languages.LANGUAGE_REGISTRY), 22)
        self.assertEqual(len(judge_languages.LANGUAGE_REGISTRY), 22)
        for lang_id, display in EXPECTED_DISPLAY_NAMES.items():
            self.assertIn(lang_id, app_languages.LANGUAGE_MAP)
            self.assertIn(lang_id, judge_languages.LANGUAGE_MAP)
            self.assertEqual(app_languages.LANGUAGE_MAP[lang_id].display_name, display)
            self.assertEqual(judge_languages.LANGUAGE_MAP[lang_id].display_name, display)

    def test_judge_executes_every_installed_language(self):
        langs_resp = self.judge_client.get("/languages")
        self.assertEqual(langs_resp.status_code, 200)
        langs = langs_resp.json()["languages"]
        installed_exec = [l["id"] for l in langs if l["available"] and l["executable"]]
        self.assertTrue(len(installed_exec) >= 2, f"Expected at least C++/Python3, got {installed_exec}")

        for lang_id in installed_exec:
            with self.subTest(language=lang_id):
                res = self.judge_client.post(
                    "/judge",
                    json={
                        "language": lang_id,
                        "source_code": HELLO_PROGRAMS[lang_id],
                        "time_limit_ms": 2000,
                        "memory_limit_mb": 256,
                        "test_cases": [{"input_data": "12 30\n", "expected_output": "42\n"}],
                    },
                )
                self.assertEqual(res.status_code, 200, res.text)
                body = res.json()
                self.assertEqual(body["verdict"], "AC", f"{lang_id} failed: {body}")
                self.assertEqual(body["passed_tests"], 1)

    def test_themis_file_io_and_verdicts(self):
        # Themis file I/O with cpp_themis
        themis_src = (
            '#include <cstdio>\n'
            'int main(){freopen("SUM.INP","r",stdin);freopen("SUM.OUT","w",stdout);'
            'long long a,b;if(scanf("%lld %lld",&a,&b)==2)printf("%lld\\n",a+b);return 0;}\n'
        )
        res = self.judge_client.post(
            "/judge",
            json={
                "language": "cpp_themis",
                "source_code": themis_src,
                "io_filename": "SUM",
                "test_cases": [{"input_data": "5 8\n", "expected_output": "13\n"}],
            },
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["verdict"], "AC")

        # Compilation Error (CE)
        ce = self.judge_client.post(
            "/judge",
            json={
                "language": "cpp17",
                "source_code": "int main() { syntax error }",
                "test_cases": [{"input_data": "", "expected_output": ""}],
            },
        )
        self.assertEqual(ce.json()["verdict"], "CE")

        # Runtime Error (RTE)
        rte = self.judge_client.post(
            "/judge",
            json={
                "language": "python3",
                "source_code": "raise RuntimeError('boom')",
                "test_cases": [{"input_data": "", "expected_output": ""}],
            },
        )
        self.assertEqual(rte.json()["verdict"], "RTE")

        # Time Limit Exceeded (TLE)
        tle = self.judge_client.post(
            "/judge",
            json={
                "language": "python3",
                "source_code": "while True: pass",
                "time_limit_ms": 200,
                "test_cases": [{"input_data": "", "expected_output": ""}],
            },
        )
        self.assertEqual(tle.json()["verdict"], "TLE")

        # Memory Limit Exceeded (MLE)
        mle_code = (
            "a = bytearray(512 * 1024 * 1024)"
            if sys.platform != "darwin"
            else "raise MemoryError('Out of memory')"
        )
        mle = self.judge_client.post(
            "/judge",
            json={
                "language": "python3",
                "source_code": mle_code,
                "memory_limit_mb": 64,
                "test_cases": [{"input_data": "", "expected_output": ""}],
            },
        )
        self.assertIn(mle.json()["verdict"], ("MLE", "RTE"))

    def test_special_modes_end_to_end(self):
        headers = {"Authorization": f"Bearer {self.token}"}

        # Output Only: AC and WA without compiler
        ac_out = self.api_client.post(
            "/api/submissions/judge",
            headers=headers,
            json={"problem_id": self.problem_id, "language": "output_only", "source_code": "7\n"},
        )
        self.assertEqual(ac_out.status_code, 201, ac_out.text)
        self.assertEqual(ac_out.json()["verdict"], "AC")

        wa_out = self.api_client.post(
            "/api/submissions/judge",
            headers=headers,
            json={"problem_id": self.problem_id, "language": "output_only", "source_code": "999\n"},
        )
        self.assertEqual(wa_out.status_code, 201)
        self.assertEqual(wa_out.json()["verdict"], "WA")

        # TEXT: stored as PENDING, rejected on /sample
        txt_sub = self.api_client.post(
            "/api/submissions/judge",
            headers=headers,
            json={"problem_id": self.problem_id, "language": "text", "source_code": "Algorithm explanation..."},
        )
        self.assertEqual(txt_sub.status_code, 201, txt_sub.text)
        self.assertEqual(txt_sub.json()["verdict"], "PENDING")

        txt_sample = self.api_client.post(
            "/api/submissions/sample",
            headers=headers,
            json={"problem_id": self.problem_id, "language": "text", "source_code": "hello"},
        )
        self.assertEqual(txt_sample.status_code, 400)

        # Scratch: honestly rejected by headless judge
        scratch_sub = self.api_client.post(
            "/api/submissions/judge",
            headers=headers,
            json={"problem_id": self.problem_id, "language": "scratch", "source_code": "{}"},
        )
        self.assertEqual(scratch_sub.status_code, 400)

        # Filter by language
        filt = self.api_client.get("/api/submissions?language=output_only")
        self.assertEqual(filt.status_code, 200)
        self.assertTrue(any(item["language"] == "output_only" for item in filt.json()))


if __name__ == "__main__":
    unittest.main()
