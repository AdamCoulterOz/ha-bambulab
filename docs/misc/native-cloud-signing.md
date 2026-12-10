# Experimental signed controls

This work is experimental and has not been established as a released feature. It permits supported existing controls on A1, X1C and X2D with explicit consent and a selected cloud or local signed-write transport. A limited A1 fan test over both signed writer routes was confirmed by telemetry; other operations and models still need physical verification. Availability of the integration's other features remains model- and firmware-dependent.

## Setup

1. Add the printer using the desired monitoring connection. Local monitoring can be combined with cloud or local signed writes while retaining Bambu Handy; no printer mode change is requested. Account login and its verification code do not provide signing credentials.
An existing LAN entry can be connected to the account in place through **Configure → Account and printer connection → Bambu Cloud**. After successful login, the integration can refresh the LAN access code from the cloud listing for the same serial; unrelated options and entity IDs are retained.
2. The installed integration offers **Configure → Signed controls: setup, renew or repair → Set up automatically**. It downloads the fixed official reviewed Bambu Handy 4.4.1 package (185,964,655 bytes), verifies its exact SHA-256 and extracts the needed bootstrap locally. No APK path or key is required. Download may take several minutes and does not currently report percentage progress. The private temporary package is removed; a failed download, hash mismatch or rejected credential leaves existing credentials unchanged. Live issuance through automatic acquisition has not been qualified.
3. Select local or cloud signed-write transport and explicitly consent to credential issuance and automatic renewal. Local requires the printer host and LAN access code; cloud requires an existing Bambu account connection. Account login remains separate from application credential setup.
4. Alternatively choose **Provision from your app package** for an operator-supplied reviewed APK, or **Import or renew credentials** for a ZIP containing exactly `slicer_key.pem`, `slicer_cert.pem` and `slicer_crl.pem`. The ZIP limit is 1 MiB, each PEM is limited to 256 KiB, and only stored or deflate compression is accepted. Use a trusted encrypted Home Assistant connection and explicitly consent.
5. The entry reloads after validation. It must establish a trusted printer session before signed controls are ready. Import and retry do not actuate a control. A successful broker publish is not proof that the printer executed a command; check printer telemetry after an action.

The older **Signed fan controls** option is a separate, narrower X1C consent. Credentials alone do not authorize the broader scope. A1 Mini and other unsupported models cannot enable the broader signed controls through this workflow. The independent transport workflow has passed offline tests and a limited A1 fan test; broader physical compatibility remains unverified.

## Internal 3MF project upload

The privately installed `bambu_lab.upload_project_file` response-only action accepts a Home Assistant-allowed local sliced 3MF and defaults to upload without printing. It checks a private snapshot, model, nozzle and material information, then uploads to a unique internal-storage name and verifies the full readback against the inspected file. Input is limited to 64 MiB, expanded ZIP content to 128 MiB and metadata to 1 MiB. Optional printing requires the broader signed-controls consent and fresh identity, readiness, error, queue, AMS and nozzle checks.

When printing is requested, the selected G-code is checked against supported command forms and printer, material, temperature, motion and nozzle limits before upload. Unknown or ambiguous commands fail closed. An upload-only result confirms transfer integrity, not that the G-code is safe or ready to print.

Choose the target `device_id` and supply `file_path`. `plate` defaults to 1, `print` defaults to false, and `use_ams` selects AMS use. When printing with AMS, provide `ams_mapping` in project-filament order. The action also accepts `timelapse`, `bed_leveling`, `flow_cali`, `vibration_cali` and `layer_inspect`; review the choices for the prepared project and printer. The response reports the upload and, if requested, the separately attempted dispatch.

The action requires a response. For example, after allowing the directory in Home Assistant and replacing the device ID, an upload-only automation action can use:

```yaml
- action: bambu_lab.upload_project_file
  data:
    device_id: YOUR_PRINTER_DEVICE_ID
    file_path: /config/prints/example.gcode.3mf
    plate: 1
    print: false
  response_variable: project_upload
```

When calling the Home Assistant service API directly, request the service response (`return_response=true`). Inspect the response before deciding what to do next.

TCP 6000 checks the printer certificate and serial by default. An explicitly selected legacy insecure-read option remains available for reads, but the new upload refuses it. Existing MQTT and FTPS TLS settings, including TLS 1.2 compatibility, do not change. A local MQTT socket write is not a broker acknowledgement or proof of printing. If delivery becomes uncertain, the writer is retired without replay and the integration needs a reload; a monitor sharing that connection is unavailable until reload, while a separate monitor continues. Check the printer and storage before any deliberate new attempt.

Both project-print actions require fresh observed printer identity, idle status and an empty queue before dispatch. Another project print is blocked after a local write until matching fresh telemetry shows that job active and then finished. If matching telemetry is unavailable or ambiguous, reload the integration only after checking the printer. Upload and print requests are not automatically replayed.

Its printer-side transfer and signed dispatch have not been hardware-qualified in Home Assistant. A separate MCP trial does not establish this action's behavior.

## Renewal and repairs

The installed account-session functionality is separate from application signing. A fresh sign-in can retain private account refresh material, journal rotation and update the verified account generation. Existing access-only sessions need a fresh sign-in to acquire refresh material; they are not silently upgraded. Uncertain exchange outcomes require reauthentication and no mutation is replayed. Explicit LAN signed controls remain independent of cloud account availability. A cloud monitor reconnects through an entry-only reload after outstanding publications settle. The current access-only session reports `reauth_required_for_refresh` and `refresh_available: false`; a live account refresh has not been performed.

Use **Import or renew credentials** with a fresh complete export before expiry. A rejected import leaves the previous credentials in place. Account credentials cannot renew signing credentials. A stale vendor CRL is rejected for managed import and retry; if a fresh export is unavailable, signed controls cannot be renewed. The integration does not extend the CRL deadline.

An entry-scoped Home Assistant repair reports credential or printer-trust problems and approaching expiry. Its actions allow import, retry with installed credentials, or disabling signing. Retry requires a selected write transport, revalidates and reloads without replaying a command; a reload alone does not establish printer acceptance. Disabling blocks both signing scopes and reloads the entry, retaining the credentials and connection settings. It sends no control command.

If the selected cloud writer is unavailable, check the account connection; for a local writer, check the printer host, LAN access code and network connectivity. The integration does not switch routes or replay a failed action.

## Security and failures

The application certificate must validate against the separately shipped, pinned application CA with fresh revocation data; the device certificate uses a separate trust bundle and must match the configured serial. This signing pin does not change HTTPS or system trust. An issuer change requires a reviewed integration update. A failure to validate or provision blocks signed commands, without plaintext fallback or automatic replay. Read-only integration behavior remains available when optional signing credentials are invalid. Treat Home Assistant backups as sensitive: they may include the privately stored signing credentials.

See [the design](../../SIGNING_DESIGN.md) for the command boundary, security model and evidence. No vendor key material or binaries are distributed by this workflow.

### Reviewed app-package provisioning

Automatic setup downloads the [official reviewed Android package](https://public-cdn.bblmw.cn/upgrade/app/software/4.4.1/app_zh_release.apk), linked from the [Bambu download page](https://bambulab.cn/zh-cn/download). You may also provide your own APK for application credential issuance and renewal. It recognizes only the reviewed Handy 4.4.1 CN package SHA-256 `88548d4d993741e95727d1675e8d997bb92586f732f1ef72ada0281921f76506`; other versions fail closed. For a supplied APK, provide an absolute path allowed by Home Assistant and visible to its process; the APK is processed locally. Standard HA file upload is limited to 100 MiB and cannot carry the reviewed package. No application bootstrap value is distributed with this integration. The bootstrap and service wrapping certificate are extracted in memory; renewal material and the resulting private signing key are stored in the owner-only managed signing snapshot, which can be included in HA backups. Use a trusted encrypted connection and protect backups accordingly. Automatic renewal is enabled by this choice and attempts issuance only within seven days of certificate or CRL expiry. A rejected request, invalid bundle or unsettled publication never authorizes a printer command.

The source route in that exact package is `defpackage/c68.java` cases 64–66, `paq.java` constructor field `f`, `o9j.java` method `G`, and `hre.java` generated secret map. `com/bambulab/bambulab/network/auth/iot/IotCertManager.java` describes the request and response lifecycle; `IotApi.java` declares the endpoint, and `IotCertConstants.java` contains the public service wrapping certificate. The wrapping certificate DER SHA-256 is `2a5e9b8fd6a3b3642b5d9f4d1fd1cd354d0d5cb2caa76e66ed76f2bb97a6d5bb`. The Android native crypto implementation was not recovered. The AES-GCM and RSA wrapping combination is based on public [Open Bamboo Networking research](https://github.com/ClusterM/open-bamboo-networking/blob/master/research/10.02-secrets.md) and one separately authorized, successful issuance interoperability experiment; it does not establish native implementation equivalence. Resulting credentials still pass the independent pinned application CA, leaf key-match and fresh issuer CRL checks.

A previous public status lookup returned HTTP 403. That observation concerned a distinct status endpoint with an inferred identifier, and does not establish whether issuance or the account was denied. Neither endpoint response proves printer authorization. The automatic-download flow is offline tested; live issuance through this UI has not been qualified.
