"""
Security Test Suite: Credential Leak Scanner
Verifies that no private bot tokens, API hashes, or sensitive credentials
are committed or present in files staged for GitHub.
"""

import os
import re
import sys
from pathlib import Path

# SHA-256 digests of sensitive credentials that must NEVER appear in git-tracked code
# (Stored as hashes so the scanner itself never leaks plaintext secrets)
import hashlib

FORBIDDEN_HASHES = {
    "0c0f78e562a2abcca84bd813d09d875a50b74308f9db338b8ba9a1a02cbdb666",
    "29efd0ff70c7c09e72f773940044a682acde6b8c022e7af7896ffaea77447dee",
    "adc8cf8e7290d5d237084c67a1e3e99dec1e3f22ace52f6c23deda2d1a767b15",
    "e48e6b75be1b064d0476893f2ef2b22cfeb1e4ae6951a6693d2dd88eb488286c",
}
_TOKEN_CANDIDATE_PATTERN = re.compile(r"[A-Za-z0-9_:\-]{12,}")

# Regex pattern for general Telegram bot tokens (e.g. 123456789:ABCdefGhIjk...)
BOT_TOKEN_PATTERN = re.compile(r"\b\d{8,11}:[A-Za-z0-9_-]{35}\b")

# Files and directories allowed to be excluded from this check
IGNORED_DIRS = {
    ".git",
    "__pycache__",
    "downloads",
    "temp",
    "extracted",
    ".pytest_cache",
    "venv",
    ".venv",
}

IGNORED_FILES = {
    ".env",                 # Local environment file (protected by .gitignore)
    "test_credentials_leak.py", # This scanner itself
}


def check_gitignore():
    """Verify that .gitignore exists and contains critical ignore rules."""
    root = Path(__file__).resolve().parent.parent
    gitignore_path = root / ".gitignore"
    if not gitignore_path.exists():
        print("[FAIL] .gitignore file does not exist!")
        return False
    
    content = gitignore_path.read_text(encoding="utf-8")
    required_ignores = [".env", "*.session", "*.ipynb"]
    missing = [req for req in required_ignores if req not in content]
    
    if missing:
        print(f"[FAIL] .gitignore is missing critical patterns: {missing}")
        return False
    
    print("[PASS] .gitignore correctly ignores sensitive files.")
    return True


def is_git_ignored(path: Path) -> bool:
    """Uses git check-ignore to check if a file is ignored by .gitignore."""
    import subprocess
    try:
        proc = subprocess.run(
            ["git", "check-ignore", "-q", str(path)],
            capture_output=True
        )
        return proc.returncode == 0
    except Exception:
        return False


def scan_files_for_leaks():
    """Recursively scan codebase for forbidden strings and token regex in all git-tracked files."""
    root = Path(__file__).resolve().parent.parent
    violations = []

    for path in root.rglob("*"):
        if path.is_dir():
            continue
        
        # Skip git internal objects
        parts = set(path.parts)
        if ".git" in parts or "__pycache__" in parts:
            continue

        # If file is ignored by .gitignore, verify it's safe from git
        if is_git_ignored(path):
            continue
        
        # Read file content
        try:
            content = path.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue
        
        # Check forbidden credential hashes (without exposing plaintext secrets)
        for token in set(_TOKEN_CANDIDATE_PATTERN.findall(content)):
            if hashlib.sha256(token.encode("utf-8")).hexdigest() in FORBIDDEN_HASHES:
                violations.append((path, "Contains forbidden private credential (SHA-256 hash match)"))

        # Check bot token pattern
        match = BOT_TOKEN_PATTERN.search(content)
        if match:
            violations.append((path, f"Contains Telegram bot token pattern: {match.group(0)[:10]}..."))

    return violations


def main():
    print("=" * 60)
    print("Running Security & Credential Leakage Verification...")
    print("=" * 60)

    gitignore_ok = check_gitignore()
    leaks = scan_files_for_leaks()

    if leaks:
        print("\n[CRITICAL ERROR] Credentials found in files to be pushed to GitHub:")
        for path, reason in leaks:
            print(f"  - {path}: {reason}")
        print("\nFix these violations before pushing to Git!")
        sys.exit(1)

    if not gitignore_ok:
        sys.exit(1)

    print("\n[SUCCESS] No credentials leaked! Code is clean and safe for GitHub.")
    print("=" * 60)
    sys.exit(0)


if __name__ == "__main__":
    main()
