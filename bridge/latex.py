"""Render tailored content into the owner's LaTeX resume. Only bullet text and the order of skills change;
headings, dates, links, stacks and layout stay exactly as written in the template."""
from __future__ import annotations

import difflib
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

ESC = {"\\": r"\textbackslash{}", "{": r"\{", "}": r"\}", "$": r"\$", "&": r"\&", "#": r"\#", "%": r"\%", "_": r"\_",
       "~": r"\textasciitilde{}", "^": r"\textasciicircum{}", "\u2013": "--", "\u2014": "---", "\u2019": "'", "\u2018": "`",
       "\u201c": "``", "\u201d": "''", "\u00a0": " "}


def escape(text: str) -> str:
    return "".join(ESC.get(c, c) for c in text)


def arg(tex: str, i: int) -> tuple[str, int]:
    """The balanced {...} argument whose opening brace is at i, and the index after it."""
    depth = 0
    for j in range(i, len(tex)):
        if tex[j] in "{}" and tex[j - 1] != "\\":
            depth += 1 if tex[j] == "{" else -1
            if depth == 0:
                return tex[i + 1:j], j + 1
    raise ValueError("unbalanced braces in template")


def plain(tex: str) -> str:
    tex = re.sub(r"\\(textbf|textit|emph|underline)\s*(?=\{)", "", tex)
    tex = re.sub(r"\\href\{[^}]*\}", "", tex).replace("---", "\u2014").replace("--", "\u2013")
    tex = re.sub(r"(?<!\\)[{}$]", "", tex)
    return re.sub(r"\s+", " ", re.sub(r"\\([&%$#_{}])", r"\1", tex)).strip()


def items(tex: str) -> list[tuple[int, int, str]]:
    out = []
    for m in re.finditer(r"\\resumeItem(?=\{)", tex):
        body, end = arg(tex, m.end())
        out.append((m.start(), end, body))
    return out


def bullet(text: str, base: list[str]) -> str:
    """LaTeX for one bullet: the template's own if unchanged, else escaped with its bold phrases and metrics kept."""
    by_text = {plain(b): b for b in base}
    if plain_eq := next((b for p, b in by_text.items() if p == re.sub(r"\s+", " ", text).strip()), None):
        return plain_eq
    near = difflib.get_close_matches(text, by_text, n=1, cutoff=0)
    src, bold = by_text[near[0]] if near else "", []
    for m in re.finditer(r"\\textbf(?=\{)", src):
        bold.append(plain(arg(src, m.end())[0]))
    spans: list[tuple[int, int]] = []
    for phrase in sorted(bold, key=len, reverse=True):
        for p in [phrase] if phrase in text else re.findall(r"\d[\d,.\u2013-]*[%KMB]?\+?", phrase):
            k = text.find(p)
            if k >= 0 and not any(a < k + len(p) and k < z for a, z in spans):
                spans.append((k, k + len(p)))
    out, pos = "", 0
    for a, z in sorted(spans):
        out += escape(text[pos:a]) + r"\textbf{" + escape(text[a:z]) + "}"
        pos = z
    return out + escape(text[pos:])


def split_skills(line: str) -> list[str]:
    return [x.strip() for x in re.split(r",\s*(?![^()]*\))", line) if x.strip()]


def skills(tex: str) -> dict[str, list[str]]:
    return {plain(m.group(1)): split_skills(plain(m.group(2))) for m in re.finditer(
        r"\\textbf\{([^}]*):\}[ ]*([^\n\\]+)", tex[tex.index(r"\section{Technical Skills}"):])}


def headings(tex: str) -> list[str]:
    """Heading text (name, title, tech stack) of each entry."""
    return [plain(x.split(r"\resumeItemListStart")[0]) for x in re.split(
        r"\\resume(?:Subheading|ProjectHeading)\s*(?=\{)", tex.split(r"\begin{document}", 1)[1])[1:]]


def fill(tex: str, data: dict, extra: list[tuple[str, str]] = ()) -> str:
    """Put the bullets, the skill order and the (category, skill) additions into the template."""
    entries = [(e["company"], e) for e in data.get("workExperience") or []] + [
        (e["name"], e) for e in data.get("personalProjects") or []]
    heads = [(m.start(), m.group(1)) for m in re.finditer(r"\\resume(Subheading|ProjectHeading)\s*(?=\{)", tex)
             if m.start() > tex.index(r"\begin{document}")]
    bounds = [h for h, _ in heads] + [tex.index(r"\section{Technical Skills}")]
    edits, used = [], set()
    for n, (start, kind) in enumerate(heads):
        head = arg(tex, tex.index("{", start))[0]
        label = plain(head).split(" | ")[0].strip()
        match = next((e for name, e in entries if plain(escape(name)) == label), None)
        if not match:
            continue  # education
        used.add(label)
        block = [x for x in items(tex) if start < x[0] < bounds[n + 1]]
        if not block or not match.get("description"):
            raise ValueError(f"no bullets for {label}")
        base = [x[2] for x in block]
        indent = re.search(r"[ \t]*$", tex[:block[0][0]]).group()
        new = ("\n\n" + indent).join(r"\resumeItem{" + bullet(x, base) + "}" for x in match["description"])
        edits.append((block[0][0], block[-1][1], new))
    if len(used) != len(entries):
        raise ValueError("template and Resume Matcher list different jobs or projects")
    for a, z, new in sorted(edits, reverse=True):
        tex = tex[:a] + new + tex[z:]
    order = {x.lower(): i for i, x in enumerate((data.get("additional") or {}).get("technicalSkills") or [])}
    cut = tex.index(r"\section{Technical Skills}")
    skills = re.sub(r"(\\textbf\{[^}]*:\}[ ]*)([^\n\\]+)", lambda m: m.group(1) + ", ".join(
        sorted(split_skills(m.group(2)), key=lambda x: order.get(x.lower(), 999))
        + [escape(n) for c, n in extra if escape(c) + ":" in m.group(1)]), tex[cut:])
    return tex[:cut] + skills


def compile_pdf(tex: str) -> bytes:
    exe = shutil.which("pdflatex") or "/Library/TeX/texbin/pdflatex"
    with tempfile.TemporaryDirectory() as d:
        Path(d, "resume.tex").write_text(tex, encoding="utf-8")
        r = subprocess.run([exe, "-interaction=nonstopmode", "-halt-on-error", "-no-shell-escape", "resume.tex"],
                           cwd=d, capture_output=True, text=True, errors="replace", timeout=120)
        pdf = Path(d, "resume.pdf")
        if r.returncode or not pdf.exists():
            raise ValueError("pdflatex failed: " + " ".join(re.findall(r"^!.*", r.stdout, re.M))[:200])
        return pdf.read_bytes()


def letter(text: str) -> str:
    body = "\n\n".join(escape(" ".join(x.split())) for x in re.split(r"\n\s*\n", text.strip()))
    return (r"\documentclass[letterpaper,11pt]{article}\usepackage[margin=1in]{geometry}\pagestyle{empty}"
            r"\setlength{\parindent}{0pt}\setlength{\parskip}{10pt}\raggedright\input{glyphtounicode}\pdfgentounicode=1"
            "\n\\begin{document}\n" + body + "\n\\end{document}\n")


def missing(base_text: str, text: str) -> list[str]:
    """Everything in the original PDF except bullets must still be there; skills may be reordered or added to."""
    norm = lambda s: re.sub(r"\s+", " ", s).strip()
    lines = [norm(x) for x in text.splitlines()]
    sets = [set(split_skills(x.split(":", 1)[-1])) for x in lines]
    out = []
    for ln in map(norm, base_text.splitlines()):
        if not ln or ln.startswith("\u2022") or ln in lines:
            continue
        if ":" in ln and any(set(split_skills(ln.split(":", 1)[1])) <= x for x in sets):
            continue
        out.append(ln)
    return out
