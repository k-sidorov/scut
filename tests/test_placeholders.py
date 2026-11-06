"""What counts as a ``${name}`` placeholder in a config, and what does not.

Each case comes from issue #35. A comment that mentioned an environment
variable, or a ``$`` in a command token meant for a program (awk's ``$1``, a
shell's ``$HOME``), made ``build`` ask for a ``-D`` or crash with a traceback.
The fix people reached for, a dummy ``-D``, was then remembered and reused
without a word. So these tests pin three rules: comments are never read, only
the braced ``${name}`` is a placeholder, and a malformed ``${`` is a one-line
error.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest
from test_factors import built, setup

from scut import config


def command(tmp_path: Path, body: str) -> list[str]:
    """The command of the first task built from `body` (one ``[program.p]``)."""
    return built(tmp_path, body)["tasks"][0]["command"]


def input_path(tmp_path: Path) -> str:
    return str(tmp_path / "inputs" / "a.dzn")


# --------------------------------------------------------------------------
# The reproduction table of issue #35
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "comment",
    ["# writes to ${OUT_DIR} at run time", "# writes to $OUT_DIR at run time"],
)
def test_a_placeholder_in_a_comment_is_not_asked_for(tmp_path, comment):
    body = f'{comment}\n[program.p]\ncommand = ["prog", "${{input}}"]  {comment}\n'
    assert command(tmp_path, body) == ["prog", input_path(tmp_path)]


def test_a_bare_dollar_name_in_a_token_is_literal(tmp_path):
    body = '[program.p]\ncommand = ["sh", "-c", "echo $HOME"]\n'
    assert command(tmp_path, body)[:3] == ["sh", "-c", "echo $HOME"]


def test_a_dollar_before_a_digit_is_literal(tmp_path):
    body = '[program.p]\ncommand = ["awk", "{print $1}", "${input}"]\n'
    assert command(tmp_path, body) == ["awk", "{print $1}", input_path(tmp_path)]


def test_a_doubled_dollar_still_gives_one(tmp_path):
    body = '[program.p]\ncommand = ["sh", "-c", "echo $$HOME"]\n'
    assert command(tmp_path, body)[:3] == ["sh", "-c", "echo $HOME"]


@pytest.mark.parametrize(
    ("token", "expected"),
    [("echo $${HOME}", "echo ${HOME}"), ("$${1}", "${1}"), ("$$$$", "$$")],
)
def test_an_escape_in_a_command_survives_the_per_task_pass(tmp_path, token, expected):
    """Command tokens are filled twice, for the config and then per task; the
    second pass must not read what the first one unescaped."""
    body = f'[program.p]\ncommand = ["sh", "-c", "{token}", "${{input}}"]\n'
    assert command(tmp_path, body) == ["sh", "-c", expected, input_path(tmp_path)]


def test_a_malformed_placeholder_is_an_error_with_its_line(tmp_path):
    cfg = setup(tmp_path, '[program.p]\ncommand = ["sh", "-c", "echo ${1}"]\n')
    line = cfg.read_text().splitlines().index('command = ["sh", "-c", "echo ${1}"]') + 1
    with pytest.raises(config.ScutError, match=rf"sweep\.toml:{line}: `\$\{{` does not start"):
        config.load(cfg, [f"root={tmp_path}", "glob=*.dzn"])


def test_a_missing_variable_is_named_as_written(tmp_path):
    """Only ``${x}`` can be missing now, so the message quotes the file's own text."""
    cfg = setup(tmp_path, '[program.p]\ncommand = ["prog", "${x}", "$y"]\n')
    with pytest.raises(
        config.ScutError, match=r"no value: \$\{x\} \(line \d+\)\nsupply -Dx=\.\.\.$"
    ):
        config.load(cfg, [f"root={tmp_path}", "glob=*.dzn"])


# --------------------------------------------------------------------------
# Comments and strings, lexically
# --------------------------------------------------------------------------


LEXICAL_CASES = [
    ('a = "x" # ${c}\n', 'a = "x" \n'),
    ('a = "a#b" # c\n', 'a = "a#b" \n'),
    ("a = 'a#b' # c\n", "a = 'a#b' \n"),
    ('a = "q\\"#" # c\n', 'a = "q\\"#" \n'),  # an escaped quote does not close
    ("a = 'q\\' # c\n", "a = 'q\\' \n"),  # a literal string has no escapes
    ('a = """\n# ${x}\n""" # c\n', 'a = """\n# ${x}\n""" \n'),
    ("a = '''\n# ${x}\n''' # c\n", "a = '''\n# ${x}\n''' \n"),
    ('a = """x"""""  # c\n', 'a = """x"""""  \n'),  # ends with two quotes of its own
    ("a = '''x'''''  # c\n", "a = '''x'''''  \n"),
    ('a = """q\\"""" # c\n', 'a = """q\\"""" \n'),  # an escaped quote, then the close
    ('a = """ "" # "" """ # c\n', 'a = """ "" # "" """ \n'),  # "" inside does not close
    ('a = "" # "b"\nc = 1\n', 'a = "" \nc = 1\n'),  # an empty string, then a comment
    ('a = ["x", "y"] # "z" # w\n', 'a = ["x", "y"] \n'),
    ("# only a comment", ""),
    ("a = 1\n#\nb = 2\n", "a = 1\n\nb = 2\n"),
]


@pytest.mark.parametrize(("raw", "expected"), LEXICAL_CASES)
def test_uncommented_removes_comments_and_keeps_lines(raw, expected):
    assert config.uncommented(raw) == expected


@pytest.mark.parametrize("raw", [raw for raw, _ in LEXICAL_CASES])
def test_toml_reads_the_uncommented_text_as_the_file(raw):
    """The promise `uncommented` makes: removing comments changes no value."""
    assert tomllib.loads(config.uncommented(raw)) == tomllib.loads(raw)


def test_a_hash_inside_a_string_is_kept(tmp_path):
    body = '[program.p]\ncommand = ["prog", "a#b", "${input}"]\n'
    assert command(tmp_path, body) == ["prog", "a#b", input_path(tmp_path)]


def test_a_placeholder_in_a_multiline_string_is_substituted(tmp_path):
    body = '[program.p]\ncommand = ["prog", """\n# ${input}"""]\n'
    assert command(tmp_path, body) == ["prog", f"# {input_path(tmp_path)}"]


def test_a_comment_does_not_count_as_a_use(tmp_path):
    """Detection and substitution read the same text: a value used only in a
    comment is reported as unused, not silently accepted."""
    cfg = setup(tmp_path, '# -Dx=... is not needed\n[program.p]\ncommand = ["prog"]\n# ${x}\n')
    text = config.uncommented(cfg.read_text())
    assert "x" not in config.referenced_names(text, cfg)
