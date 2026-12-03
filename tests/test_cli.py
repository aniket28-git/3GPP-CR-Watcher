"""Command-line parsing."""

from cr_watcher.main import build_parser, normalise_specs_arg, parse_specs


def parse(argv):
    args = build_parser().parse_args(normalise_specs_arg(argv))
    return args.command, parse_specs(args.specs)


def test_specs_before_command():
    assert parse(["--specs", "38.300", "24.301", "fetch"]) == ("fetch", ["38.300", "24.301"])


def test_specs_with_commas_and_other_options():
    assert parse(["--specs", "38.300,24.301", "-v", "run", "--no-digest"]) == ("run", ["38.300", "24.301"])
    assert parse(["-v", "--specs", "38.322", "--offline", "x", "fetch"]) == ("fetch", ["38.322"])


def test_no_specs_means_config_list():
    assert parse(["fetch"]) == ("fetch", None)
