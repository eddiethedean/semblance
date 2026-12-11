"""Render adapter operation tables from the manifests shipped in the wheels."""

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def on_page_markdown(markdown, page, **kwargs):
    marker = "<!-- adapter-operations -->"
    if marker not in markdown:
        return markdown
    adapter = page.file.src_path.removesuffix("-coverage.md").split("/")[-1]
    manifest_path = (
        ROOT
        / "packages"
        / f"semblance-{adapter}"
        / "src"
        / f"semblance_{adapter}"
        / "compatibility.yaml"
    )
    with manifest_path.open(encoding="utf-8") as stream:
        manifest = yaml.safe_load(stream)
    rows = [
        f"Adapter version **{manifest['packageVersion']}**. Vendor documentation baseline **{manifest['documentedAt']}**.",
        "",
        "| Operation | Method and path | Support | Notes |",
        "| --- | --- | --- | --- |",
    ]
    for operation in manifest["operations"]:
        name = operation["operationId"]
        if source := operation.get("docsUrl"):
            name = f"[{name}]({source})"
        route = f"{operation['method']} {operation['path']}"
        notes = operation.get("notes", "").replace("|", r"\|").replace("\n", " ")
        rows.append(f"| {name} | `{route}` | {operation['supportLevel']} | {notes} |")
    return markdown.replace(marker, "\n".join(rows))
