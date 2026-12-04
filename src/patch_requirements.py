"""Read version requirements from metadata published alongside a patch bundle."""

from urllib.parse import quote

from src import utils


def metadata_url(release: dict, entry: dict) -> str:
    for asset in release.get("assets") or ():
        if asset.get("name", "").lower() in {"patches-list.json", "patches.json"}:
            return asset.get("browser_download_url") or ""
    # Some patch authors only publish the generated list in the source tree.
    # Read the resolved release tag, because branch HEAD can target newer APKs.
    if (entry.get("provider") or "github").lower() == "github":
        user, repo, tag = entry.get("user"), entry.get("repo"), release.get("tag_name")
        if user and repo and tag and tag != "?":
            return f"https://raw.githubusercontent.com/{user}/{repo}/refs/tags/{quote(tag, safe='')}/patches-list.json"
    return ""


def targets(metadata: dict, package: str, experimental: bool = False) -> dict[str, set[str]]:
    """Map versions in default-patch coverage order to accepted version codes.

    An empty code set means upstream specifies no code restriction for that
    version. Codes are pooled across ABIs since universal APKs can be reused
    for per-ABI builds. The builder checks ABI compatibility separately.
    """
    if not isinstance(metadata, dict) or not isinstance(metadata.get("patches"), list):
        return {}

    coverage: dict[str, int] = {}
    codes: dict[str, set[str]] = {}
    unrestricted: set[str] = set()
    for patch in metadata["patches"]:
        if not isinstance(patch, dict) or not patch.get("default", patch.get("use", True)):
            continue
        seen: set[str] = set()
        compatibility = patch.get("compatibility") or patch.get("compatiblePackages")
        if isinstance(compatibility, dict):
            versions = compatibility.get(package)
            compatibility = [{"packageName": package, "targets": [
                {"version": version} for version in versions
            ]}] if isinstance(versions, list) else []
        for app in compatibility or ():
            if not isinstance(app, dict) or app.get("packageName") != package:
                continue
            for target in app.get("targets") or ():
                if not isinstance(target, dict) or (target.get("isExperimental", target.get("experimental")) and not experimental):
                    continue
                version = target.get("version")
                if not isinstance(version, str) or not version.strip():
                    continue
                version = version.strip()
                seen.add(version)
                version_codes = target.get("versionCodes")
                valid_codes = {
                    str(value) for value in (version_codes or {}).values()
                    if str(value).isdigit()
                } if isinstance(version_codes, dict) else set()
                codes.setdefault(version, set()).update(valid_codes)
                if not valid_codes:
                    unrestricted.add(version)
        for version in seen:
            coverage[version] = coverage.get(version, 0) + 1

    versions = sorted(coverage, key=lambda version: (
        coverage[version], utils.normalize_version(version), version
    ), reverse=True)
    return {version: set() if version in unrestricted else codes[version] for version in versions}
