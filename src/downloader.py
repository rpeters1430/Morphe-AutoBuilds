import json
import logging
import re
import time
from pathlib import Path
from src import (
    utils,
    build_config,
    apkpure,
    session,
    uptodown,
    aptoide,
    apkmirror,
    github,
    apkcombo,
    apkfab,
    apk_metadata,
    patch_requirements,
)

# True when the last successful download_platform() picked a version the
# patches don't list (they list none, or force/fallback took the store's
# newest). Such builds follow the store, so the update planner has to watch
# the store for new versions of them. Read by src/__main__.py.
last_download_from_store = False
_release_requirements: dict[Path, dict] = {}


class UnknownPatchCompatibilityError(ValueError):
    """The configured patch release could not confirm app compatibility."""



def download_resource(url: str, name: str = None) -> Path:
    res = utils.get_with_retry(url, stream=True)
    res.raise_for_status()
    final_url = res.url

    if not name:
        name = utils.extract_filename(res, fallback_url=final_url)
        # Store titles end up in names (APKPure: "Strava:+Run,+Bike,+Walk.xapk").
        name = re.sub(r"[^\w.()-]+", "_", name).strip("_") or "download"

    filepath = Path(name)
    total_size = int(res.headers.get('content-length', 0))
    downloaded_size = 0

    with filepath.open("wb") as file:
        for chunk in res.iter_content(chunk_size=8192):
            if chunk:
                file.write(chunk)
                downloaded_size += len(chunk)

    logging.info(
        f"URL: {final_url} [{downloaded_size}/{total_size}] -> \"{filepath}\" [1]"
    )

    return filepath

def download_required(
    source: str,
    patches_channel: str = build_config.SOURCE_CHANNEL,
    cli_channel: str = build_config.SOURCE_CHANNEL,
) -> tuple[list[Path], str]:
    source_path = Path("sources") / f"{source}.json"
    with source_path.open() as json_file:
        repos_info = json.load(json_file)

    # Handle bundle format
    if isinstance(repos_info, dict) and "bundle_url" in repos_info:
        return download_from_bundle(repos_info)

    repos_info = build_config.apply_channels(repos_info, patches_channel, cli_channel)

    # Handle old list format
    name = repos_info[0]["name"]
    downloaded_files = []

    for repo_info in repos_info[1:]:
        release = utils.detect_release(repo_info)
        entry_name = (
            repo_info.get("repo")
            or repo_info.get("project")
            or repo_info.get("name")
            or ""
        ).lower()

        first_download = len(downloaded_files)
        for asset in release["assets"]:
            asset_name = asset["name"]
            asset_url = asset["browser_download_url"]
            if asset_name.endswith(".asc") or asset_name.lower() in {"patches-list.json", "patches.json"}:
                continue

            # Keep the existing Morphe-specific asset filtering.
            if "morphe-patches" in entry_name or "morphe-cli" in entry_name:
                if asset_name.endswith(".mpp") or (
                    asset_name.lower().endswith(".jar")
                ):
                    downloaded_files.append(download_resource(asset_url))
            else:
                downloaded_files.append(download_resource(asset_url))

        bundles = [
            path for path in downloaded_files[first_download:]
            if (path.suffix in {".mpp", ".rvp"} or
                (path.suffix == ".jar" and "patches" in path.name.lower()))
            and not utils.is_patch_side_file(path)
        ]
        for bundle in bundles:
            _release_requirements.pop(bundle.resolve(), None)
        metadata_url = patch_requirements.metadata_url(release, repo_info)
        if metadata_url and len(bundles) == 1:
            try:
                # curl_cffi responses are not context managers.
                response = session.get(metadata_url, timeout=30)
                if response.status_code == 404:
                    continue
                response.raise_for_status()
                _release_requirements[bundles[0].resolve()] = response.json()
                logging.info("Loaded upstream patch requirements from %s", metadata_url)
            except Exception as error:  # optional metadata; never fail the build
                logging.warning("Could not read upstream patch requirements from %s: %s", metadata_url, error)

    return downloaded_files, name

def download_from_bundle(bundle_info: dict) -> tuple[list[Path], str]:
    """Download resources from a bundle URL"""
    bundle_url = bundle_info["bundle_url"]
    name = bundle_info.get("name", "bundle-patches")
    
    logging.info(f"Downloading bundle from {bundle_url}")
    
    # Download the bundle JSON
    res = session.get(bundle_url)
    res.raise_for_status()
    bundle_data = res.json()
    
    downloaded_files = []
    
    # Check API version and structure
    if "patches" in bundle_data:
        # API v4 format
        patches = bundle_data.get("patches", [])
        integrations = bundle_data.get("integrations", [])
        
        # Download patches (JAR files)
        for patch in patches:
            if "url" in patch:
                filepath = download_resource(patch["url"])
                downloaded_files.append(filepath)
                logging.info(f"Downloaded patch: {patch.get('name', 'unknown')}")
        
        # Download integrations (APK files)
        for integration in integrations:
            if "url" in integration:
                filepath = download_resource(integration["url"])
                downloaded_files.append(filepath)
                logging.info(f"Downloaded integration: {integration.get('name', 'unknown')}")
    
    # Also download CLI (still needed) - try ReVanced CLI first
    try:
        cli_release = utils.detect_github_release("revanced", "revanced-cli", "latest")
        for asset in cli_release["assets"]:
            if asset["name"].endswith(".asc"):
                continue
            if asset["name"].endswith(".jar") and "cli" in asset["name"].lower():
                filepath = download_resource(asset["browser_download_url"])
                downloaded_files.append(filepath)
                logging.info("Downloaded ReVanced CLI")
                break
    except Exception as e:
        logging.warning(f"Could not download ReVanced CLI: {e}")
    
    return downloaded_files, name

def download_platform(
    app_name: str,
    platform: str,
    cli: str,
    patches: str,
    arch: str = None,
    override_version: str = None,
    experimental: bool = False,
    force: bool = False,
    supported_only: bool = True,
) -> tuple[Path | None, str | None, list[str]]:
    global last_download_from_store
    last_download_from_store = False
    try:
        config_path = Path("apps") / platform / f"{app_name}.json"
        config = None
        if config_path.exists():
            with config_path.open() as json_file:
                config = json.load(json_file)
        else:
            # These providers need an explicit repository or publisher slug;
            # a package ID from another store cannot identify their location.
            if platform in ("github", "apkmirror", "apkfab"):
                logging.info(f"Skipping {platform} for {app_name}: no explicit provider config")
                return None, None, []
            # Fallback: search other platform config directories for this app
            for other_platform in ["apkmirror", "uptodown", "apkpure", "aptoide", "github", "apkcombo"]:
                if other_platform == platform:
                    continue
                other_path = Path("apps") / other_platform / f"{app_name}.json"
                if other_path.exists():
                    try:
                        with other_path.open() as json_file:
                            other_cfg = json.load(json_file)
                        if other_cfg.get("package"):
                            config = {
                                "name": other_cfg.get("name", app_name),
                                "package": other_cfg["package"],
                                "version": other_cfg.get("version", ""),
                                "arch": other_cfg.get("arch", "universal"),
                                "type": other_cfg.get("type", "APK"),
                                "dpi": other_cfg.get("dpi", "nodpi"),
                                "org": other_cfg.get("org", app_name)
                            }
                            logging.info(f"Synthesized {platform} config for {app_name} from {other_platform}")
                            break
                    except Exception:
                        continue

        if not config or not config.get("package"):
            raise FileNotFoundError(f"Config file not found for {app_name} on {platform}")
        
        # Override arch only if explicitly specified non-universal, or if config has no arch set
        if arch and arch != "universal":
            config['arch'] = arch
        elif 'arch' not in config or not config['arch']:
            config['arch'] = arch or "universal"

        platform_module = globals()[platform]

        # Candidate versions (in the CLI's recommended coverage order):
        # - If config pins a version: only try that.
        # - Else if override provided (retry path): try only that.
        # - Else ask the patching CLI for compatible versions and try those.
        #   Latest fallback requires an explicit supported_only=False override
        #   or a confirmed version-agnostic patch set.
        # - The store's latest is never used when it predates every supported
        #   version (a stale mirror) or with supported_only, and with force it
        #   is tried first.
        pinned = (config.get("version") or "").strip()
        upstream = patch_requirements.targets(
            _release_requirements.get(Path(patches).resolve(), {}), config["package"], experimental,
        )
        # The CLI can only list names. A matching release manifest also gives
        # exact version codes and can supply targets the CLI could not list.
        def compatible_versions():
            cli_versions = utils.get_supported_versions(
                config["package"], cli, patches, include_experimental=experimental
            )
            if cli_versions is None and upstream:
                return list(upstream)
            return cli_versions

        supported: list[str] | None = None  # None: not asked (pinned/override)
        if (override_version or pinned) and supported_only and not force:
            supported = compatible_versions()
            requested_version = override_version or pinned
            if supported is None:
                raise UnknownPatchCompatibilityError(
                    f"Cannot determine whether pinned version {requested_version} for {app_name} "
                    "is supported; refusing to build"
                )
            if supported and requested_version not in supported:
                if override_version:
                    raise UnknownPatchCompatibilityError(
                        f"Pinned version {requested_version} for {app_name} is not "
                        f"confirmed by the patch bundle (supported: {supported}); refusing to build"
                    )
                logging.info(
                    f"Skipping {platform} for {app_name}: provider-pinned version "
                    f"{requested_version} is not patch-supported (supported: {supported})"
                )
                return None, None, []
        if override_version:
            candidates = [override_version]
        elif pinned:
            candidates = [pinned]
        else:
            compat = compatible_versions()
            if compat is None and not force:
                raise UnknownPatchCompatibilityError(
                    f"Cannot determine patch-compatible versions for {app_name} "
                    f"(package {config['package']}); refusing to fall back to the "
                    f"store's latest and ship a build with skipped patches"
                )
            supported = list(compat or [])
            candidates = list(supported)
            latest = None
            if not (supported_only and supported and not force):
                try:
                    latest = platform_module.get_latest_version(app_name, config)
                except Exception as e:
                    logging.debug(f"Could not get latest version for {app_name} on {platform}: {e}")
            if latest:
                if latest not in candidates and _older_than_all(latest, supported):
                    # Checked before force too: force means "newer than the
                    # patches list", not a stale mirror's years-old build.
                    logging.info(
                        f"{platform} latest {latest} for {app_name} is older than every "
                        f"patch-supported version {supported}; not using it"
                    )
                elif force:
                    candidates = [latest] + [v for v in candidates if v != latest]
                elif latest not in candidates and not (supported_only and supported):
                    candidates.append(latest)

        last_error: Exception | None = None
        for version in candidates:
            if not version:
                continue
            codes = upstream.get(version, set()) if not force else set()
            try:
                provider_config = config
                if codes and platform == "apkmirror":
                    provider_config = {**config, "version_codes": codes}
                download_link = platform_module.get_download_link(version, app_name, provider_config)
                if not download_link:
                    raise ValueError(f"{platform}: no download link for {app_name} version {version}")
                filepath = download_resource(download_link)
                if codes:
                    try:
                        apk_metadata.check_input_version_code(filepath, config["package"], codes)
                    except Exception:
                        filepath.unlink(missing_ok=True)
                        raise
                last_download_from_store = supported is not None and version not in supported
                if supported and version not in supported:
                    logging.warning(
                        f"⚠️ {app_name}: none of the patch-supported versions {supported} "
                        f"could be downloaded from {platform}; building its latest {version}, "
                        f"so patches tied to those versions may be skipped"
                    )
                return filepath, version, candidates
            except Exception as e:
                last_error = e
                logging.info("%s: %s %s: %s", platform, app_name, version, e)
                continue

        raise last_error or ValueError(f"No downloadable versions found for {app_name} on {platform}")

    except UnknownPatchCompatibilityError:
        # A patch compatibility error is separate from provider availability.
        raise
    except Exception as e:
        logging.error(f"Unexpected error: {e}")
        return None, None, []

def _older_than_all(version: str, supported: list[str]) -> bool:
    """True when the patches name versions and `version` predates all of them.
    Stale store mirrors (e.g. Aptoide serving pokecardex 5.13.0 when patches
    need 8.7.2) otherwise yield a build where every patch is skipped."""
    have = utils.normalize_version(version)
    wanted = [w for w in (utils.normalize_version(v) for v in supported if v) if w]
    return bool(have and wanted) and all(have < w for w in wanted)


# Per-platform download functions, tried in order by the builder.
def _platform_downloader(platform: str):
    def download(
        app_name: str,
        cli: str,
        patches: str,
        arch: str = None,
        override_version: str = None,
        experimental: bool = False,
        force: bool = False,
        supported_only: bool = True,
    ) -> tuple[Path | None, str | None, list[str]]:
        return download_platform(
            app_name, platform, cli, patches, arch, override_version, experimental, force,
            supported_only,
        )
    download.__name__ = f"download_{platform}"
    return download

download_apkmirror = _platform_downloader("apkmirror")
download_github = _platform_downloader("github")
download_apkpure = _platform_downloader("apkpure")
download_aptoide = _platform_downloader("aptoide")
download_uptodown = _platform_downloader("uptodown")
download_apkcombo = _platform_downloader("apkcombo")
download_apkfab = _platform_downloader("apkfab")

def download_apkeditor() -> Path:
    max_retries = 3
    for attempt in range(max_retries):
        try:
            release = utils.detect_github_release("REAndroid", "APKEditor", "latest")

            for asset in release["assets"]:
                if asset["name"].startswith("APKEditor") and asset["name"].endswith(".jar"):
                    return download_resource(asset["browser_download_url"])

            raise RuntimeError("APKEditor .jar file not found in the latest release")
        except Exception as e:
            if attempt == max_retries - 1:
                raise RuntimeError(f"Failed to download APKEditor after {max_retries} attempts: {e}")
            logging.warning(f"APKEditor download attempt {attempt + 1} failed: {e}. Retrying...")
            time.sleep(2)  # Wait 2 seconds before retry
