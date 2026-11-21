# LVTOJ Docker Judge Worker

## 1. Supported Languages (22 Registry Entries)

The judge worker exposes `GET /health` and `GET /languages` to report **real runtime availability** (no faked compilers). The frontend automatically hides any language whose runtime is not installed in the active judge container.

| ID | Display Name | Mode | Compiler / Runtime | Notes |
|---|---|---|---|---|
| `c` | C | Compiled | `gcc -O2 -pipe -lm` | Standard C |
| `c11` | C11 | Compiled | `gcc -O2 -std=c11 -pipe -lm` | ISO C11 |
| `cpp03` | C++03 | Compiled | `g++ -O2 -std=c++03 -pipe` | ISO C++03 |
| `cpp11` | C++11 | Compiled | `g++ -O2 -std=c++11 -pipe` | ISO C++11 |
| `cpp14` | C++14 | Compiled | `g++ -O2 -std=c++14 -pipe` | ISO C++14 |
| `cpp17` | C++17 | Compiled | `g++ -O2 -std=c++17 -pipe` | ISO C++17, supports `<CODE>.INP`/`.OUT` |
| `cpp20` | C++20 | Compiled | `g++ -O2 -std=c++20 -pipe` | ISO C++20 |
| `cpp_themis` | C++ (Themis) | Compiled | `g++ -O2 -std=c++17 -pipe -lm` | Themis convention (stdin/stdout & `<CODE>.INP`/`.OUT`) |
| `go` | Go | Compiled | `go build` | Uses `GOMEMLIMIT` |
| `java8` | Java 8 | Compiled | `JAVA_8_HOME` (`javac`/`java`) | Temurin 8, uses `-Xmx` |
| `java25` | Java 25 | Compiled | `JAVA_25_HOME` (`javac`/`java`) | Temurin 25, uses `-Xmx` |
| `kotlin` | Kotlin | Compiled | `kotlinc 2.0.21` + `java` | Compiles to `Main.jar`, uses `-Xmx` |
| `pascal` | Pascal | Compiled | `fpc -O2 -Mobjfpc -Sh` | Free Pascal Object Pascal mode |
| `pascal_themis` | Pascal (Themis) | Compiled | `fpc -O2 -Mtp -Sg` | Free Pascal Turbo Pascal mode for Themis |
| `python2` | Python 2 | Interpreted | `python2 -B` | Optional (EOL in Debian 12; reported unavailable unless installed) |
| `python3` | Python 3 | Interpreted | `python3 -B` | Python 3.11+ |
| `pypy2` | PyPy 2 | Interpreted | `pypy2` / `pypy` | Optional (EOL; reported unavailable unless installed) |
| `pypy3` | PyPy 3 | Interpreted | `pypy3` | Debian `pypy3` |
| `rust` | Rust | Compiled | `rustc -O` | Native binary |
| `output_only` | Output Only | Special | Direct output comparison | No compiler; supports single output or `=== TEST N ===` sections |
| `text` | TEXT | Special | Plain text storage | Non-executable; saved with verdict `PENDING` for manual review |
| `scratch` | Scratch | Special | `.sb3` / `project.json` | Not executable in headless Docker sandbox (disabled for auto-judge) |

## 2. Build & Run Docker Judge (on Judge Host)

```bash
cd judge-worker
export JUDGE_API_TOKEN="your-secret-token"
docker compose up -d --build
```

Verify available runtimes:
```bash
curl -s http://localhost:9000/languages | python3 -m json.tool
```

## 3. Connect from Backend (`prod`)

Add to `/home/ttd/lvtoj-backend/.env` on `prod`:
```env
JUDGE_SERVER_URL=http://<TAILSCALE_IP_OF_JUDGE_HOST>:9000
JUDGE_API_TOKEN=your-secret-token
RANKING_ENABLED=true
```
Then restart the backend:
```bash
sudo systemctl restart lvtoj-backend.service
```
