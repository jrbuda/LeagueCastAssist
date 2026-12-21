# Windows release trust and antivirus false positives

Windows Defender can quarantine a perfectly legitimate PyInstaller build. The
detections are frequently generic ML labels rather than a finding about a
specific line of code. On the maintainer's machine, a separate PyInstaller app
was repeatedly hit by both:

- `Trojan:Win32/Bearfoos.A!ml` (and `Bearfoos.B!ml`) — a file-based ML
  detection on an unsigned, packed Python executable.
- `Behavior:Win32/DefenseEvasion.A!ml` — a behavior detection attributed to that
  app's `updater.exe` while it was performing an in-place update/repair. That
  updater also invokes PowerShell to terminate the old process, so the log
  identifies the responsible process but not the exact API call that tripped
  the rule.

LeagueCastAssist uses the same broad patterns. There is no code fix that makes
an unsigned, self-extracting installer-style executable guaranteed to be
ignored by Defender. The goal is to remove the signals that make it look like
a dropper, and to give Microsoft an accountable publisher to trust.

## Current status

As of 2026-12-20:

| Signal | LeagueCastAssist status |
|---|---|
| Authenticode signature on `LeagueCastAssist.exe` | **Not signed** |
| Authenticode signature on the bundled `updater.exe` | **Not signed** |
| Main executable layout | PyInstaller onefile, extracts to `%TEMP%` |
| Update helper | Separate PyInstaller onefile, copied out of the app bundle at update time |
| UPX compression requested | **No** (`--noupx`; UPX is not used by the build) |
| Windows version resource | **Yes**, generated from `__version__` |
| Process-hiding flags on update launch | **Removed** (`DETACHED_PROCESS` and `CREATE_NEW_PROCESS_GROUP` are no longer used) |
| Update integrity check | SHA-256 from the GitHub release/digest, no Authenticode verification or publisher check |

The remaining high-risk combination is therefore **unsigned binaries + a
self-extracting main executable + an extracted, self-replacing update helper**.
The changes already made reduce heuristic noise but do not remove that
combination. Signing and replacing the update mechanism are still required
before treating releases as Defender-resistant.

## Required controls

### 1. Authenticode-sign every shipped executable

This is the only durable mitigation. Every public release must have a valid
signature from a certificate chaining to a Microsoft-trusted root, with a
timestamp. Sign with the same publisher identity for every release so reputation
can accumulate.

For the current single-file layout, sign in this order:

1. Build `updater.exe`.
2. Sign `updater.exe`.
3. Build `LeagueCastAssist.exe` with the signed updater embedded.
4. Sign the final `LeagueCastAssist.exe`.
5. Verify both signatures and the timestamp counter-signature.
6. Hash the final artifact and publish.

Signing only the outer exe is not enough: the embedded updater is copied to
disk and run separately on update, so it needs its own signature.

The downloaded update must also be verified before launch. File integrity
against the release SHA-256 is already checked; a future signed build should
also verify that the PE is signed by the expected publisher and reject anything
else.

### 2. Stop shipping an extracted, self-replacing updater

The `Behavior:Win32/DefenseEvasion.A!ml` events were attributed to the sibling
app's updater during an in-place update. LeagueCastAssist's updater does not use
PowerShell, but it still performs the same wait/rename/replace/relaunch shape;
the Defender entry does not tell us which individual action was decisive.
Options, in descending order of preference:

1. **Signed installer (Inno Setup/MSI) plus an onedir app.** The app no longer
   extracts itself, and updates run a normal signed installer rather than
   renaming and replacing the running executable.
2. **A separately distributed, signed updater helper.** Do not copy an
   executable out of the app bundle at runtime. The helper remains a
   self-replacer, but it is not a dropped payload and is signed.
3. **Keep the current bundled updater temporarily, but sign both binaries and
   remove the behavior flags.** This is the smallest change; it does not remove
   the dropped-helper pattern, so it should not be the final state.

Switching to a folder build affects packaging, update tests, and the documented
"everything beside the exe" layout. Plan that migration separately; do not
assume a silent updater swap makes it safe.

### 3. Keep the build metadata honest and deterministic

`scripts/write_version_info.py` generates Windows version resources from
`src/league_cast_assist/__init__.py`. Both executables now carry `CompanyName`,
`ProductName`, `FileDescription`, `OriginalFilename`, and matching
`FileVersion`/`ProductVersion`. Signing policies such as SignPath's require
these metadata values to be set and to match across a release.

Release builds pass `--noupx`. UPX-packed executables are a long-standing
antivirus false-positive trigger, and there is no benefit here: the build never
had UPX installed in CI, so the flag only made the outcome environment-dependent.

### 4. Use a release gate

Before publishing, run:

```powershell
.\scripts\verify_windows_release.ps1
```

The script checks both files' version metadata and requires a valid,
timestamped Authenticode signature. It exits non-zero if either file is
unsigned. Use `-AllowUnsigned` only for local QA builds.

The equivalent manual checks are:

```powershell
Get-AuthenticodeSignature -LiteralPath dist\updater.exe |
    Format-List Status,StatusMessage,SignerCertificate,TimeStamperCertificate
Get-AuthenticodeSignature -LiteralPath dist\LeagueCastAssist.exe |
    Format-List Status,StatusMessage,SignerCertificate,TimeStamperCertificate
(Get-Item -LiteralPath dist\LeagueCastAssist.exe).VersionInfo |
    Format-List CompanyName,ProductName,FileDescription,FileVersion,ProductVersion
```

`Status` must be `Valid` and the signer must be the expected publisher. A
release should fail, not merely warn, when signing is configured and this check
does not pass.

### 5. Submit the first signed build to Microsoft

After signing, submit the exact release file to Microsoft's
[file submission portal](https://www.microsoft.com/en-us/wdsi/filesubmission)
as an incorrectly detected file. Include the SHA-256, product version, and the
Defender detection name. This is the correct escalation path for a false
positive; signing makes the submission much more likely to be resolved.

Users must not be told to disable real-time protection. "Allow on device" for a
file whose SHA-256 matches the published checksum is an emergency workaround,
not a release fix.

## Code-signing options

Microsoft's current guidance compares the practical options:

- **[SignPath Foundation](https://signpath.org/terms)** — free code signing for
  qualifying open-source projects. The certificate is issued to SignPath
  Foundation, and each release requires manual approval. Eligibility includes
  an OSI-approved license, no proprietary components, active maintenance, and a
  published code-signing policy on the project's home page. LeagueCastAssist is
  public and MIT-licensed, so it is a plausible applicant, but acceptance is
  SignPath's decision.
- **Azure Artifact Signing** (formerly Trusted Signing) — Microsoft's
  recommended paid option for non-Store distribution, approximately
  $9.99/month. Organizations in the USA, Canada, the EU, and the UK are
  eligible; individual developers are currently limited to the USA and Canada.
  Identity validation takes a few business days, and CI signing does not need a
  hardware token.
- **OV certificate** from a public CA — typically $150–300/year, with the private
  key on an HSM or hardware token. Available worldwide.
- **EV certificate** — more expensive and, since 2024, no longer an instant
  SmartScreen bypass. Buy it only if an enterprise customer requires it.
- **Self-signed certificate** — useful for local testing only. It does not
  establish public trust and will still produce SmartScreen blocks.

Signing does not guarantee a clean SmartScreen result for a brand-new publisher;
reputation builds over releases. It does remove the "unknown publisher / no
accountable author" risk factor and is the prerequisite for an effective
false-positive appeal.

References:

- [Microsoft: Code signing options for Windows app developers](https://learn.microsoft.com/windows/apps/package-and-deploy/code-signing-options)
- [Microsoft: SmartScreen reputation for developers](https://learn.microsoft.com/windows/apps/package-and-deploy/smartscreen-reputation)
- [SignPath Foundation conditions](https://signpath.org/terms)

## Lab checks before publishing

Run these on a clean Windows machine or VM with up-to-date Defender signatures:

1. Download the release from GitHub and confirm the SHA-256 sidecar.
2. Check signatures and version metadata as shown above.
3. Run a Defender custom scan on the file:
   `Start-MpScan -ScanType CustomScan -ScanPath <file>`.
4. Launch the app normally from Explorer, then exercise a real update from the
   previous release.
5. Query recent Defender events (IDs 1116/1117) for the app path:

```powershell
Get-WinEvent -FilterHashtable @{
    LogName = 'Microsoft-Windows-Windows Defender/Operational'
    StartTime = (Get-Date).AddDays(-7)
} | Where-Object { $_.Id -in 1116, 1117 -and $_.Message -match 'LeagueCastAssist' }
```

Local Defender results are a smoke test, not proof. Cloud ML models and
signature updates change independently of this repository.

## Release checklist

- [ ] Version bumped in `pyproject.toml` and `src/league_cast_assist/__init__.py`.
- [ ] `updater.exe` signed and timestamped.
- [ ] `LeagueCastAssist.exe` built with the signed updater and then signed.
- [ ] Version resource reports the release version.
- [ ] `scripts\verify_windows_release.ps1` passes without `-AllowUnsigned`.
- [ ] Clean-VM launch and previous-version update tested.
- [ ] SHA-256 sidecar regenerated and published.
- [ ] Signed release submitted for Microsoft false-positive review.
