import json
import logging
import re
import os
from sys import exit
from pathlib import Path
from os import getenv
import subprocess
import datetime
from src import (
    r2,
    utils,
    release,
    downloader,
    build_config,
    apk_metadata,
)

def _should_retry_with_older_version(output: str | None) -> bool:
    """Detect common patterns that indicate the chosen app version is not
    actually compatible with the selected patches (fingerprint mismatch, etc.)."""
    if not output:
        return False
    t = output.lower()
    return (
        "failed to match the fingerprint" in t
        or "patch.patchexception" in t
        or ("fingerprint" in t and "failed" in t)
        or "patching aborted" in t
        or "no patches were applied" in t
    )

_cli_help_cache: dict[str, str] = {}

# Manifest the planner wrote for this run; carries each entry's patch state.
PATCH_STATE_FILE = Path(getenv("PATCH_STATE_FILE") or "build-plan/new_manifest.json")

# Patch state of the last run_build() that listed its patches, for the sidecar.
last_patch_state: dict | None = None


def _app_package(app_name: str) -> str:
    for cfg in sorted(Path("apps").glob(f"*/{app_name}.json")):
        try:
            package = json.loads(cfg.read_text(encoding="utf-8")).get("package")
        except Exception:
            continue
        if package:
            return package
    return ""


def _previous_patch_state(app_name: str, source: str) -> tuple[set[str], set[str]]:
    """(known, auto-enabled) patch names recorded by earlier builds."""
    known: set[str] = set()
    auto: set[str] = set()
    try:
        entries = json.loads(PATCH_STATE_FILE.read_text(encoding="utf-8")).get("entries", {})
    except Exception:
        return known, auto
    for entry in entries.values():
        if entry.get("app_name") == app_name and entry.get("source") == source:
            known.update(entry.get("known_patches") or [])
            auto.update(entry.get("auto_patches") or [])
    return known, auto


def _new_patches_to_enable(app_name: str, source: str, settings: dict,
                           cli: Path, patches: Path) -> list[str]:
    """Record newly available patches without overriding developer defaults.

    Legacy auto-enabled choices are deliberately dropped. Only explicit
    include rules/options may opt into patches that upstream disables.
    """
    global last_patch_state
    last_patch_state = None
    package = _app_package(app_name)
    listed = utils.list_app_patches(package, str(cli), str(patches)) if package else None
    if not listed:
        return []

    known, _ = _previous_patch_state(app_name, source)
    fresh = [n for n in listed if known and n not in known]
    for n in fresh:
        state = "on by default" if listed[n] else "off by default, leaving it disabled"
        logging.info(f"🆕 New patch for {app_name}: {n} ({state})")

    last_patch_state = {"known_patches": sorted(listed), "auto_patches": []}
    return []


def _cli_supports(cli: Path, flag: str) -> bool:
    """True if `<cli> patch --help` lists the flag. Older ReVanced CLIs lack
    some of the options Morphe CLI has, and fail on unknown flags."""
    key = str(cli)
    if key not in _cli_help_cache:
        try:
            proc = subprocess.run(
                ["java", "-jar", key, "patch", "--help"],
                capture_output=True, text=True, timeout=120,
            )
            _cli_help_cache[key] = (proc.stdout or "") + (proc.stderr or "")
        except Exception as e:
            logging.debug(f"Could not read CLI help for {cli}: {e}")
            _cli_help_cache[key] = ""
    return flag in _cli_help_cache[key]


def _optional_flags(cli: Path, settings: dict) -> list[str]:
    flags = []
    for key, flag in (("exclusive", "--exclusive"), ("continue_on_error", "--continue-on-error")):
        if not settings.get(key):
            continue
        if _cli_supports(cli, flag):
            flags.append(flag)
        else:
            logging.warning(f"⚠️  {cli.name} has no {flag}; ignoring '{key}'")
    return flags


def _warn_if_32bit_only(apk: Path, app_name: str, arch: str) -> None:
    """Flag an input whose native code only targets armeabi-v7a.

    Such an APK installs on no 64-bit-only phone (Obtainium reports
    "failureIncompatible"), which usually means a store handed back its
    32-bit split instead of the arm64 one.
    """
    import zipfile
    try:
        with zipfile.ZipFile(apk) as z:
            abis = {n.split("/")[1] for n in z.namelist() if n.startswith("lib/") and n.count("/") >= 2}
    except Exception as e:
        logging.debug(f"ABI inspection failed for {apk}: {e}")
        return
    if abis and "arm64-v8a" not in abis:
        logging.warning(
            f"⚠️  {app_name} ({arch}) only contains native libraries for {sorted(abis)}; "
            "it will not install on 64-bit-only devices"
        )


# Split-APK bundle containers morphe-cli merges on its own (by extension).
MORPHE_BUNDLE_SUFFIXES = (".apkm", ".xapk", ".apks")

# Native-library ABIs each build keeps (x86 is always dropped).
KEEP_ARCHES = {
    "arm64-v8a": "arm64-v8a",
    "armeabi-v7a": "armeabi-v7a",
    "universal": "arm64-v8a,armeabi-v7a",
}


def _is_bundle(path: Path) -> bool:
    """True for a split-APK bundle: a zip holding .apk files, or a file with a
    bundle extension."""
    import zipfile
    if path.suffix.lower() in (*MORPHE_BUNDLE_SUFFIXES, ".zip"):
        return True
    try:
        if zipfile.is_zipfile(path):
            with zipfile.ZipFile(path, "r") as z:
                return any(n.endswith(".apk") for n in z.namelist())
    except Exception as e:
        logging.debug(f"Zip inspection failed for {path}: {e}")
    return False


def _merge_bundle(bundle: Path) -> Path:
    """Merge a split bundle into one .apk with APKEditor. If the merge fails,
    the file is renamed to .apk in case it is really a standalone APK."""
    logging.info(f"Input file is a bundle ({bundle.name}), using APKEditor to merge")
    apk_editor = downloader.download_apkeditor()
    merged_apk = bundle.with_suffix(".apk")
    merged_apk.unlink(missing_ok=True)
    try:
        utils.run_process([
            "java", "-jar", str(apk_editor), "m",
            "-f",
            "-i", str(bundle),
            "-o", str(merged_apk)
        ], silent=True, check=True)
        bundle.unlink(missing_ok=True)
        return merged_apk
    except Exception as e:
        logging.warning(f"APKEditor merge failed ({e}); checking if file can be used as standalone APK")
        if bundle.exists():
            merged_apk.unlink(missing_ok=True)
            os.replace(bundle, merged_apk)
        return merged_apk


def _strip_arch_libs(apk: Path, arch: str) -> None:
    """Remove native libraries the target architecture doesn't need."""
    # Check before stripping: removing every library from a wrong-ABI APK
    # does not turn that APK into a platform-independent app.
    abis = apk_metadata.inspect_abis(apk, arch, allow_extra=True)
    keep = set(KEEP_ARCHES[arch].split(","))
    utils.strip_zip_entries(apk, [f"lib/{abi}/*" for abi in abis if abi not in keep])


_FILTERING_PATCHES = re.compile(
    r"Filtering patches for\s+(\S+)\s+v(\S+(?:\s+build\s+\d+|\s*\(\d+\))?)",
    re.IGNORECASE,
)
_BUILD_SUFFIX = re.compile(r"(?:\s+build\s+\d+|\s*\(\d+\))\s*$", re.IGNORECASE)


def _version_without_build(version: str) -> str:
    """Drop a trailing `` build <digits>`` or parenthetical build number."""
    return _BUILD_SUFFIX.sub("", version).strip()


def _run_patch(cli: Path, patches: Path, input_apk: Path, output_apk: Path,
               is_morphe: bool, args: list[str], downloaded_version: str | None = None) -> None:
    if is_morphe:
        logging.info("🔧 Using Morphe patching system...")
        command = [
            "java", "-jar", str(cli),
            "patch", "--patches", str(patches),
            "--out", str(output_apk), str(input_apk),
            *args
        ]
        output = utils.run_process(command, capture=True, stream=True)
        _reject_empty_patch_run(output, command, output_apk, downloaded_version=downloaded_version)
        return

    logging.info("🔧 Using ReVanced patching system...")
    cli_name = Path(cli).name.lower()
    is_revanced_v6_or_newer = (
        'revanced-cli-6' in cli_name or 'revanced-cli-7' in cli_name or 'revanced-cli-8' in cli_name
    )
    if is_revanced_v6_or_newer:
        command = [
            "java", "-jar", str(cli),
            "patch", "-p", str(patches), "-b",
            "--out", str(output_apk), str(input_apk),
            *args
        ]
    else:
        command = [
            "java", "-jar", str(cli),
            "patch", "--patches", str(patches),
            "--out", str(output_apk), str(input_apk),
            *args
        ]
    output = utils.run_process(command, capture=True, stream=True)
    _reject_empty_patch_run(output, command, output_apk, downloaded_version=downloaded_version)


def _reject_empty_patch_run(
    output: str | None,
    command: list[str],
    output_apk: Path,
    downloaded_version: str | None = None,
) -> None:
    """Some CLIs exit successfully when every selected patch was incompatible."""
    if re.search(r"failed to load patches|NoClassDefFoundError|ClassNotFoundException", output or "", re.IGNORECASE):
        output_apk.unlink(missing_ok=True)
        message = "Patch bundle could not load; check CLI/patcher API compatibility. Refusing to publish."
        raise subprocess.CalledProcessError(1, command, output=f"{output}\n{message}")
    if re.search(r"\bApplying\s+0\s+patch(?:es)?\b", output or "", re.IGNORECASE):
        output_apk.unlink(missing_ok=True)
        message = "No patches were applied; refusing to publish an unpatched APK."
        logging.error(message)
        raise subprocess.CalledProcessError(1, command, output=f"{output}\n{message}")

    if downloaded_version and output:
        downloaded = utils.normalize_version(_version_without_build(downloaded_version))
        for match in _FILTERING_PATCHES.finditer(output):
            package, filtered = match.group(1), match.group(2).strip().rstrip(".")
            if utils.normalize_version(_version_without_build(filtered)) != downloaded:
                output_apk.unlink(missing_ok=True)
                message = (
                    f"Patch CLI filtered {package} v{filtered}, "
                    f"which is not the downloaded v{downloaded_version}."
                )
                logging.error(message)
                raise subprocess.CalledProcessError(1, command, output=f"{output}\n{message}")


def run_build(app_name: str, source: str, arch: str = "universal", settings: dict | None = None,
              tools: tuple[list[Path], str] | None = None) -> str:
    """Build APK for specific architecture. `tools` is download_required()'s
    result; pass it to reuse one CLI/patches download across arches."""
    settings = settings or build_config.get_entry(app_name, source)
    experimental = settings["experimental"]
    force = settings["force"]
    supported_only = settings["supported_only"]
    pinned_version = settings["version"] or None

    download_files, name = tools or downloader.download_required(
        source, settings["patches_channel"], settings["cli_channel"]
    )

    # Log downloaded files for debugging
    logging.info(f"📦 Downloaded {len(download_files)} files for {source}:")
    for file in download_files:
        logging.info(f"  - {file.name} ({file.stat().st_size} bytes)")

    # DETECT SOURCE TYPE BASED ON DOWNLOADED FILES
    is_morphe = False
    is_revanced = False

    # Check file contents to determine source type
    for file in download_files:
        if "morphe-cli" in file.name.lower():
            is_morphe = True
            break
        elif "revanced-cli" in file.name.lower():
            is_revanced = True
            break

    # If not detected by CLI name, check patch file extension
    if not is_morphe and not is_revanced:
        for file in download_files:
            if file.suffix == ".mpp":
                is_morphe = True
                break
            elif file.suffix in [".rvp", ".jar"] and "patches" in file.name.lower():
                is_revanced = True
                break

    # If still not detected, fallback to source name
    if not is_morphe and not is_revanced:
        is_morphe = "morphe" in source.lower() or "custom" in source.lower()
        is_revanced = not is_morphe  # Default to ReVanced if not Morphe

    logging.info(f"🔍 Detected: {'Morphe' if is_morphe else 'ReVanced'} source type")

    # FIND FILES BASED ON DETECTED TYPE
    if is_morphe:
        # Find Morphe files - prefer non-dev version
        cli = utils.find_file(download_files, contains="morphe-cli", suffix=".jar", exclude=["dev"])
        if not cli:
            # Fallback to any Morphe CLI
            cli = utils.find_file(download_files, contains="morphe", suffix=".jar")
        
        if not cli:
            cli = utils.find_file(download_files, suffix=".jar")
        patches = utils.find_patches_file(download_files, ".mpp")
    else:
        # Find ReVanced files
        cli = utils.find_file(download_files, contains="revanced-cli", suffix=".jar")
        patches = utils.find_patches_file(download_files, ".rvp")

        if not patches:
            # Try .jar extension for patches
            patches = utils.find_file(
                [f for f in download_files if not utils.is_patch_side_file(f)], contains="patches", suffix=".jar"
            )

    # Validate tools
    if not cli:
        logging.error(f"❌ CLI not found for source: {source}")
        logging.error(f"Available files: {[f.name for f in download_files]}")
        return None
    if not patches:
        logging.error(f"❌ Patches not found for source: {source}")
        logging.error(f"Available files: {[f.name for f in download_files]}")
        return None

    logging.info(f"✅ Using CLI: {cli.name}")
    logging.info(f"✅ Using patches: {patches.name}")

    download_methods = [
        downloader.download_github,
        downloader.download_apkmirror,
        downloader.download_apkpure,
        downloader.download_aptoide,
        downloader.download_uptodown,
        downloader.download_apkcombo,
        downloader.download_apkfab,
    ]

    # Newer morphe-cli merges split bundles itself; --striplibs marks those
    # releases and is needed to build per-arch APKs from a bundle.
    use_native_bundles = is_morphe and _cli_supports(cli, "--striplibs")
    if is_morphe and not use_native_bundles:
        logging.info(f"{cli.name} has no --striplibs; bundles will be merged with APKEditor")

    input_apk = None
    version = None
    candidates: list[str] = []
    used_method = None
    # Ask every source for a patch-supported version before any source falls
    # back to its newest build; otherwise an early store's latest would win
    # over a later store that has the exact version the patches name.
    passes = [supported_only] if pinned_version else ([True] if supported_only else [True, False])
    for only_supported in passes:
        if not only_supported:
            logging.warning(
                f"No source had a patch-supported version of {app_name}; "
                f"falling back to the stores' latest versions"
            )
        for method in download_methods:
            downloaded, downloaded_version, downloaded_candidates = method(
                app_name, str(cli), str(patches), arch,
                override_version=pinned_version, experimental=experimental, force=force,
                supported_only=only_supported,
            )
            if not downloaded:
                continue
            is_bundle = _is_bundle(downloaded)
            if not utils.ensure_signed_android_archive(downloaded, bundle=is_bundle):
                logging.warning(f"Trying next download source after {method.__name__}")
                continue
            try:
                apk_metadata.inspect_abis(downloaded, arch, allow_extra=True, bundle=is_bundle)
            except (ValueError, OSError) as error:
                logging.warning(f"Rejecting {method.__name__} input: {error}; trying next source")
                downloaded.unlink(missing_ok=True)
                continue
            input_apk, version, candidates = downloaded, downloaded_version, downloaded_candidates
            used_method = method
            break
        if input_apk is not None:
            break

    if input_apk is None or not used_method or not version:
        logging.error(f"❌ Failed to download APK for {app_name}")
        logging.error("All download sources failed. Skipping this app.")
        return None

    # Try the downloaded version first, then (if available) other compatible
    # versions from the patch set. This prevents a single bad/overstated
    # compatibility entry from breaking the whole build.
    versions_to_try: list[str] = [version]
    if candidates and version in candidates:
        versions_to_try += [v for v in candidates if v != version]

    new_patches = _new_patches_to_enable(app_name, source, settings, cli, patches)
    if new_patches:
        settings = {**settings, "include_patches": [*settings["include_patches"], *new_patches]}
    patch_args = build_config.patch_cli_args(settings)
    force_args = ["--force"] if force else []
    extra_flags = _optional_flags(cli, settings)
    if patch_args or extra_flags:
        logging.info(f"🧩 Patch selection: {' '.join([*extra_flags, *patch_args])}")

    attempts = [(version, used_method)]
    attempts.extend((version, method) for method in download_methods if method != used_method)
    attempts.extend((ver, method) for ver in versions_to_try[1:] for method in download_methods)
    last_patch_error = None
    for attempt_idx, (ver, method) in enumerate(attempts):
        if attempt_idx > 0:
            logging.warning(
                f"Retrying {app_name}/{source}/{arch} {ver} via {method.__name__}"
            )
            if input_apk is not None:
                input_apk.unlink(missing_ok=True)

            input_apk, version, _ = method(
                app_name, str(cli), str(patches), arch,
                override_version=ver, experimental=experimental, force=force,
                supported_only=supported_only,
            )
            if input_apk is None:
                continue
            if not utils.ensure_signed_android_archive(input_apk, bundle=_is_bundle(input_apk)):
                logging.warning(f"Re-downloaded archive for {ver} is unusable; trying next provider")
                continue
            try:
                apk_metadata.inspect_abis(input_apk, arch, allow_extra=True, bundle=_is_bundle(input_apk))
            except (ValueError, OSError) as error:
                logging.warning(f"Rejecting {method.__name__} input: {error}")
                continue
            version = ver

        # --- Normalize/merge input into .apk when needed ---
        native_bundle = False
        if input_apk.suffix != ".apk":
            target_apk = input_apk.with_name(f"{input_apk.stem}.apk" if not input_apk.name.endswith(".apk") else input_apk.name)

            if _is_bundle(input_apk) and use_native_bundles:
                # morphe-cli merges .apkm/.xapk/.apks itself; it only goes by
                # the extension, so give other bundle containers (.zip) one.
                if input_apk.suffix.lower() not in MORPHE_BUNDLE_SUFFIXES:
                    bundle = input_apk.with_suffix(".apks")
                    bundle.unlink(missing_ok=True)
                    os.replace(input_apk, bundle)
                    input_apk = bundle
                logging.info(f"Input file is a bundle ({input_apk.name}); handing it to {cli.name} to merge")
                native_bundle = True
            elif _is_bundle(input_apk):
                input_apk = _merge_bundle(input_apk)
            else:
                logging.info(f"Normalizing standalone APK filename to {target_apk.name}")
                if input_apk != target_apk:
                    target_apk.unlink(missing_ok=True)
                    os.replace(input_apk, target_apk)
                    input_apk = target_apk

            if not input_apk.exists():
                logging.error("Processed APK file not found")
                raise RuntimeError("Processed APK file not found")

            # Clean up filename: remove build number like (1575420) and -1575420.
            # Only strip 6+ digit build-number tokens so legitimate short version
            # segments (e.g. "app-2_0") are not mangled.
            clean_name = re.sub(r'\(\d+\)', '', input_apk.name)  # Remove (1575420)
            clean_name = re.sub(r'-\d{6,}_', '_', clean_name)  # Remove -1575420_ -> _
            if clean_name != input_apk.name:
                clean_apk = input_apk.with_name(clean_name)
                clean_apk.unlink(missing_ok=True)
                os.replace(input_apk, clean_apk)
                input_apk = clean_apk

            logging.info(f"Normalized APK file: {input_apk}")

        # --- ARCHITECTURE-SPECIFIC PROCESSING ---
        # A bundle's native libraries sit inside its split APKs, so they can't
        # be stripped here; morphe-cli strips them after merging (--striplibs).
        bundle_args: list[str] = []
        if native_bundle:
            apk_metadata.inspect_abis(input_apk, arch, allow_extra=True, bundle=True)
            bundle_args = ["--striplibs", KEEP_ARCHES.get(arch, KEEP_ARCHES["universal"])]
        else:
            if arch in ("universal", "arm64-v8a"):
                _warn_if_32bit_only(input_apk, app_name, arch)

        # Keep standalone inputs untouched: signature-spoofing patches read
        # their original signing certificate. Strip libraries only on output.
        if not utils.ensure_usable_android_archive(input_apk, bundle=native_bundle):
            logging.warning(f"Processed archive for {version} is unusable; trying next version")
            continue

        # Include architecture in output filename
        output_apk = Path(f"{app_name}-{arch}-patch-v{version}.apk")

        # morphe-cli writes its merge of a bundle next to the output and
        # deletes it afterwards; a crash can leave it behind, where the
        # workflows' *.apk globs would publish it.
        cli_merged_apk = Path(f"{input_apk.stem}-merged.apk")

        try:
            try:
                _run_patch(cli, patches, input_apk, output_apk, is_morphe,
                           [*patch_args, *force_args, *extra_flags, *bundle_args],
                           downloaded_version=version)
            except subprocess.CalledProcessError as e:
                # Resource-table errors can come from the split merge. Try
                # APKEditor for those before changing stock APKs.
                output = (e.output or "").lower()
                if not native_bundle or (
                    _should_retry_with_older_version(output) and "rebuilding apk failed" not in output
                ):
                    raise
                logging.warning(
                    f"⚠️  {cli.name} could not patch the bundle directly; "
                    "merging it with APKEditor and patching again"
                )
                cli_merged_apk.unlink(missing_ok=True)
                output_apk.unlink(missing_ok=True)
                native_bundle = False
                input_apk = _merge_bundle(input_apk)
                if arch in ("universal", "arm64-v8a"):
                    _warn_if_32bit_only(input_apk, app_name, arch)
                if not utils.ensure_usable_android_archive(input_apk):
                    logging.warning(f"Fallback merge for {version} is unusable; trying next version")
                    continue
                _run_patch(cli, patches, input_apk, output_apk, is_morphe,
                           [*patch_args, *force_args, *extra_flags],
                           downloaded_version=version)
        except subprocess.CalledProcessError as e:
            # Remove temp input apk; we'll re-download if retrying.
            cli_merged_apk.unlink(missing_ok=True)
            input_apk.unlink(missing_ok=True)
            output_apk.unlink(missing_ok=True)

            if not _should_retry_with_older_version(e.output):
                raise
            last_patch_error = e
            continue

        # Patch succeeded -> cleanup input and sign.
        cli_merged_apk.unlink(missing_ok=True)
        input_apk.unlink(missing_ok=True)
        _strip_arch_libs(output_apk, arch)
        if not utils.ensure_usable_android_archive(output_apk):
            raise RuntimeError("Patched APK is unusable after architecture processing")
        if arch in ("universal", "arm64-v8a"):
            _warn_if_32bit_only(output_apk, app_name, arch)

        signed_apk = Path(utils.release_safe_filename(f"{app_name}-{arch}-{name}-v{version}.apk"))

        apksigner = utils.find_apksigner()
        if not apksigner:
            raise RuntimeError("apksigner not found")

        # Keep the configured TikTok build from receiving ordinary Play Store
        # updates, matching Morphe's Disable Play Store updates behavior.
        if app_name == "tiktok":
            from src.play_updates import disable_play_store_updates

            disable_play_store_updates(output_apk)
            aligned_apk = output_apk.with_suffix(".aligned.apk")
            aligned_apk.unlink(missing_ok=True)
            try:
                zipalign = apk_metadata.find_build_tool("zipalign")
                utils.run_process([
                    zipalign, "-f", "-P", "16", "4",
                    str(output_apk), str(aligned_apk),
                ])
                aligned_apk.replace(output_apk)
            finally:
                aligned_apk.unlink(missing_ok=True)

        try:
            utils.run_process([
                str(apksigner), "sign", "--verbose",
                "--ks", "keystore/public.jks",
                "--ks-pass", "pass:public",
                "--key-pass", "pass:public",
                "--ks-key-alias", "public",
                "--in", str(output_apk), "--out", str(signed_apk)
            ], capture=True, stream=True)
        except Exception as e:
            logging.warning(f"Standard signing failed: {e}")
            logging.info("Trying alternative signing method...")

            utils.run_process([
                str(apksigner), "sign", "--verbose",
                "--min-sdk-version", "21",
                "--ks", "keystore/public.jks",
                "--ks-pass", "pass:public",
                "--key-pass", "pass:public",
                "--ks-key-alias", "public",
                "--in", str(output_apk), "--out", str(signed_apk)
            ], capture=True, stream=True)

        output_apk.unlink(missing_ok=True)
        artifact = _verify_output(signed_apk, arch)
        # Different patch builds of the same app version must not overwrite
        # the working release asset before a replacement upload completes.
        immutable = Path(utils.release_safe_filename(
            f"{app_name}-{arch}-{source}-r{artifact['sha256'][:16]}-v{version}.apk"))
        meta_path = Path("build_meta") / f"{signed_apk.name}.json"
        try:
            signed_apk.replace(immutable)
            meta_path.replace(Path("build_meta") / f"{immutable.name}.json")
        except Exception:
            signed_apk.unlink(missing_ok=True)
            immutable.unlink(missing_ok=True)
            meta_path.unlink(missing_ok=True)
            raise
        signed_apk = immutable
        print(f"✅ APK built: {signed_apk.name}")
        return str(signed_apk)

    if last_patch_error is not None:
        raise last_patch_error
    return None

def _run_url() -> str:
    repo, run = getenv("GITHUB_REPOSITORY"), getenv("GITHUB_RUN_ID")
    return f"{getenv('GITHUB_SERVER_URL', 'https://github.com')}/{repo}/actions/runs/{run}" if repo and run else ""


def _verify_output(apk: Path, arch: str) -> dict:
    try:
        artifact = apk_metadata.verify_apk(apk, arch)
    except Exception:
        # Release workflows collect *.apk, including partial outputs. Never
        # leave a rejected signed artifact where those globs can pick it up.
        apk.unlink(missing_ok=True)
        raise
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    meta_dir = Path("build_meta")
    meta_dir.mkdir(exist_ok=True)
    (meta_dir / f"{apk.name}.json").write_text(json.dumps({
        "artifact": artifact, "last_success_at": now,
        "last_attempt_at": now, "run_url": _run_url(),
    }), encoding="utf-8")
    return artifact


def _record_failure(app: str, source: str, arch: str, error: str) -> None:
    directory = Path("build_records")
    directory.mkdir(exist_ok=True)
    safe = f"{app}__{source}__{arch}".replace("/", "_")
    (directory / f"{safe}.json").write_text(json.dumps({
        "key": f"{app}|{source}|{arch}", "app_name": app, "source": source,
        "arch": arch, "status": "failed", "error": error[:500],
        "last_attempt_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "run_url": _run_url(),
    }), encoding="utf-8")


def _write_build_meta(apk_path: str, follows_store: bool) -> None:
    """Sidecar for scripts/record_build.py: facts about the build that the APK
    filename doesn't carry."""
    meta_dir = Path("build_meta")
    meta_dir.mkdir(exist_ok=True)
    path = meta_dir / f"{Path(apk_path).name}.json"
    meta = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(
        json.dumps({**meta, "follows_store": follows_store, **(last_patch_state or {})}),
        encoding="utf-8")


def main():
    app_name = getenv("APP_NAME")
    source = getenv("SOURCE")

    if not app_name or not source:
        logging.error("APP_NAME and SOURCE environment variables must be set")
        exit(1)

    settings = build_config.get_entry(app_name, source)
    logging.info(
        f"⚙️  {app_name}/{source}: patches={settings['patches_channel']} "
        f"cli={settings['cli_channel']} experimental={settings['experimental']} "
        f"force={settings['force']} version={settings['version'] or 'auto'} "
        f"exclusive={settings['exclusive']} continue_on_error={settings['continue_on_error']}"
    )

    # An explicit ARCH (manual runs) wins over the configured arches.
    env_arch = (getenv("ARCH") or "").strip()
    arches = [env_arch] if env_arch else settings["arches"]

    # force patches the store's newest version whatever the patches list.
    force_follows = bool(settings["force"]) and not settings["version"]
    # Download the CLI and patches once for every arch: saves the repeat
    # downloads, and all arches are patched with the same release even if a
    # new one is published mid-build. (The app APK is still fetched per arch:
    # stores can serve arch-specific variants.)
    try:
        tools = downloader.download_required(
            source, settings["patches_channel"], settings["cli_channel"]
        )
    except Exception as e:
        logging.error(f"❌ Could not download the patch tools for {source}: {e}")
        for arch in arches:
            _record_failure(app_name, source, arch, f"Patch tool download failed: {e}")
        exit(1)

    built_apks = []
    failed_arches = []
    for arch in arches:
        error = "No compatible APK could be downloaded or patched; see build logs."
        logging.info(f"🔨 Building {app_name} for {arch} architecture...")
        # One arch failing (e.g. a patch error) must not throw away the arches
        # that already built.
        try:
            apk_path = run_build(app_name, source, arch, settings, tools)
        except Exception as e:
            logging.error(f"❌ {app_name}/{source}/{arch} failed: {e}")
            error = str(e)
            apk_path = None
        if apk_path:
            built_apks.append(apk_path)
            _write_build_meta(apk_path, follows_store=force_follows or downloader.last_download_from_store)
            print(f"✅ Built {arch} version: {Path(apk_path).name}")
        else:
            _record_failure(app_name, source, arch, error)
            failed_arches.append(arch)

    print(f"\n🎯 Built {len(built_apks)} APK(s) for {app_name}:")
    for apk in built_apks:
        print(f"  📱 {Path(apk).name}")

    if not built_apks:
        logging.error(f"❌ No APKs were built for {app_name}/{source}")
        exit(1)

    if failed_arches:
        # Partial success keeps the job green so the built APKs still ship;
        # flag the missing arches where they'll be seen. They are retried on
        # the next run because they get no build record.
        failed = ", ".join(failed_arches)
        print(f"::warning title={app_name} partially built::"
              f"{app_name}/{source} failed for {failed}; the previous APK is kept for those")
        summary = getenv("GITHUB_STEP_SUMMARY")
        if summary:
            with open(summary, "a", encoding="utf-8") as f:
                f.write(f"### ⚠️ {app_name} ({source}) partially built\n\n"
                        f"Failed architectures: {failed}. The previous APK is kept "
                        f"for those and they are retried on the next run.\n")

if __name__ == "__main__":
    main()
