"""Discovery in one bounded pass: sampling, and variation detected without per-file state."""
from labcatalog.discover import Discoverer
from labcatalog.discover import discoverer as disc
from labcatalog.discover import stats
from labcatalog.model import Card, FileRecord, Hdu


def rec(i, run, **fields):
    return FileRecord(f"sha256:{i:064x}", f"c/t/{run}/f{i}.fits", "s", "p", fields)


def hdu(index, kind, extname, **cards):
    return Hdu(index, kind, extname, None,
               [Card(k, "float" if isinstance(v, float) else "str", v, None)
                for k, v in cards.items()])


def analyse(files, per_file):
    """per_file(i, f) -> the file's HDUs. Files must be in run order, as Discoverer.run sorts them."""
    stream = ((f.content_id, h) for i, f in enumerate(files) for h in per_file(i, f))
    return Discoverer(None, None, "x").analyse("p", files, stream, "now")


def test_varies_per_run_per_file_per_hdu():
    files = [rec(i, f"r{i // 4}", slot=i % 4) for i in range(12)]
    reg = analyse(files, lambda i, f: [hdu(0, "primary", "PRIMARY", RUNK=float(i // 4),
                                           FILEK=float(i), CONST="x")])
    kws = reg.scopes["primary"]["keywords"]
    assert kws["RUNK"]["varies"] == "per_run"
    assert kws["FILEK"]["varies"] == "per_file"
    assert kws["CONST"]["varies"] == "constant"
    assert (kws["FILEK"]["min"], kws["FILEK"]["max"]) == (0, 11)


def test_variation_between_merged_scopes_is_seen():
    """Each scope alone is constant; only together do they vary."""
    files = [rec(i, "r0") for i in range(4)]

    def per_file(i, f):
        # AMPE and AMPF disagree inside every file -> per_hdu once merged
        amps = [hdu(1, "image", "AMPE", G=1.0), hdu(2, "image", "AMPF", G=2.0)]
        # one amp tile-compressed in some files, plain in others, with a different value:
        # constant per scope, but varying between the files of one run once merged
        seg = hdu(3, "compimage" if i % 2 else "image", "SEG", V=float(i % 2))
        return [hdu(0, "primary", "PRIMARY", X="a"), *amps, seg]

    reg = analyse(files, per_file)
    assert reg.scopes["AMPE|AMPF"]["keywords"]["G"]["varies"] == "per_hdu"
    assert reg.scopes["SEG"]["keywords"]["V"]["varies"] == "per_file"
    assert reg.scopes["SEG"]["files"] == 4 and reg.scopes["AMPE|AMPF"]["files"] == 4


def test_sampling_keeps_exact_summaries(monkeypatch):
    files = [rec(i, f"r{i // 50}", slot=i % 8, level=float(i % 5)) for i in range(400)]

    def per_file(i, f):
        return [hdu(0, "primary", "PRIMARY", SERN=f"s{f.fields['slot']}",
                    LVL=f.fields["level"], T=-113.0 + i / 1000, RUNK=float(i // 50))]

    full = analyse(files, per_file)
    monkeypatch.setattr(disc, "SAMPLE_FILES", 40)
    part = analyse(files, per_file)
    assert full.sample_files is None and 10 < part.sample_files < 100
    a, b = full.scopes["primary"], part.scopes["primary"]
    assert a["files"] == b["files"] == 400
    for kw in ("SERN", "LVL", "T", "RUNK"):  # exact whatever the sample
        ea, eb = a["keywords"][kw], b["keywords"][kw]
        for k in ("type", "varies", "cardinality", "min", "max", "presence"):
            assert ea.get(k) == eb.get(k), (kw, k)
    assert b["keywords"]["SERN"]["filename_relations"]["slot"] == "one_to_one"
    assert b["keywords"]["LVL"]["filename_relations"]["level"] == "equals"
    assert analyse(files, per_file).sample_files == part.sample_files  # deterministic sample


def test_state_does_not_grow_with_unsampled_files(monkeypatch):
    monkeypatch.setattr(disc, "SAMPLE_FILES", 20)
    files = [rec(i, "r0") for i in range(3000)]
    seen = {}
    orig = stats.ScopeStats.report

    def spy(self, *a, **k):
        seen.update(self.keywords)
        return orig(self, *a, **k)

    monkeypatch.setattr(stats.ScopeStats, "report", spy)
    reg = analyse(files, lambda i, f: [hdu(0, "primary", "PRIMARY", T=float(i), S=f"v{i}")])
    for ks in seen.values():
        assert len(ks.sample_first) < 100 and not ks.sample_vals
        assert len(ks.values) == stats.MAX_DISTINCT  # distinct values are capped
    assert reg.scopes["primary"]["keywords"]["S"]["cardinality"] == f">{stats.MAX_DISTINCT}"
    assert reg.scopes["primary"]["keywords"]["T"]["max"] == 2999  # range still exact
