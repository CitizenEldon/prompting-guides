from prompting_guides import core, discovery, net, pages


def test_manifest_loads_and_slugs_unique():
    m = core.load_manifest()
    keys = [(p.lab, p.slug) for p in m.pages]
    assert len(keys) == len(set(keys))
    assert {lab.id for lab in m.labs} >= {
        "anthropic",
        "openai",
        "google",
        "xai",
        "meta",
        "qwen",
        "moonshot",
        "zai",
        "deepseek",
        "minimax",
    }


def test_slug_from_url_disambiguates_generic_names():
    assert (
        discovery.slug_from_url("https://x/docs/en/models/sonnet-5-5/migration-guide.md")
        == "migration-guide-sonnet-5-5"
    )
    assert discovery.slug_from_url("https://x/docs/whats-new-gemini-4-neon.md") == "whats-new-gemini-4-neon"


def test_volatile_lines_do_not_count_as_changes():
    a = "# Page\n\nUpdated: 53 minutes ago\n\nBody text."
    b = "# Page\n\nUpdated: 2 hours ago\n\nBody text."
    assert pages.content_hash(a) == pages.content_hash(b)
    assert pages.content_hash(a) != pages.content_hash(a + " more")


def test_discover_filters(monkeypatch, tmp_path):
    index = b"- [New](https://d/x/prompting-claude-opus-6.md)\n- [Old](https://d/x/prompting-claude-opus-5.md)\n- [Other](https://d/x/pricing.md)"
    monkeypatch.setattr(net, "get", lambda url, **kw: net.Response(200, index))
    lab = core.Lab(
        id="anthropic",
        name="A",
        indexes=["https://d/llms.txt"],
        discover=[r"prompting-claude-[a-z0-9-]+\.md$"],
        ignore=[r"prompting-claude-opus-5\.md$"],
        model_from=[r"prompting-claude-([a-z0-9-]+)\.md$"],
        model_prefix="claude-",
    )
    manifest = core.Manifest(labs=[lab], pages=[], models=[], aliases={})
    found, read, unread = discovery.candidates(lab, manifest, tmp_path, [], net.Fetcher())
    assert not unread
    ledger = {"labs": {}, "records": {}}
    pending = discovery.update(ledger, lab, manifest, found, read, [])
    assert pending == ["https://d/x/pricing"]
    pages = discovery.included_pages(ledger, lab, manifest)
    assert [(p.slug, p.models) for p in pages] == [("prompting-claude-opus-6", ["claude-opus-6"])]
