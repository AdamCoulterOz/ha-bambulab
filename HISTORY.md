# Decision history

## 2026-11-21 — Source licensing correction

Corrected independently written integration changes to use the repository MIT license. Earlier AGPL labels and a claimed licensing blocker for this work were incorrect. Protocol research and interoperability sources remain attributed.

## 2026-11-20 — Account refresh and sign-in

Added a private account refresh journal, atomic generations and safeguards against replay after uncertain exchanges. Existing access-only sessions remain usable and require a fresh sign-in to acquire refresh material. An opaque-token validation and failed-persistence retry defect was corrected; the account and related regression suite passed 117 tests. A normal fresh sign-in subsequently stored refresh material and an uncached owned-history read succeeded. A live refresh exchange has not been exercised.

## 2026-11-20 — Direct remote media and expanded account actions

Replaced the prior companion-service path with request-scoped direct networking, preserving application proof, the shared operation lock and bounded outputs. Protocol vectors, native crypto fixtures and exact-image tests informed the implementation. Corrected continuation-frame handling, ordered CTRL completion and executor-future lifecycle handling; the final direct and lifecycle suite passed 162 tests. Normal HA camera, list, download, history, historical-thumbnail and archive reads succeeded on one printer with verified output cleanup. No remote mutation or physical print is established by these reads.

Added bounded history paging, owned thumbnails, explicit remote upload/delete/archive actions and automatic acquisition of a reviewed Handy package. Cloud dispatch prepares a selected-plate configuration and preview before uploading the unchanged full print 3MF. Source validation comprised 629 combined tests plus 94 focused and 37 helper post-fix tests; those suites overlap. Live remote mutations, automatic package issuance, cloud task dispatch and server cover processing remain unverified.

A HACS update later replaced the private component with stock source. The accepted complete component was reconstructed from its captured base and overlay and restored with source-hash and state-continuity guards; normal read qualification passed again. Deployment-specific receipts remain in private operator state.

## 2026-11-20 — Application signing and cloud dispatch

Added explicitly opted-in app-package issuance and renewal alongside direct import. Bundles require a pinned application CA, matching key and fresh issuer CRL; signing and device trust remain separate. Renewal preserves sequence state and waits for unsettled publication. The protocol design references [PR #2121](https://github.com/greghesp/ha-bambulab/pull/2121), [Open Bamboo Networking](https://github.com/ClusterM/open-bamboo-networking) and reviewed Handy behavior. An explicit cloud-file route sends one signed task request as dispatch and history creation, with no subsequent MQTT print or automatic replay. HTTP proof uses native OpenSSL operations; the focused source suite passed 247 tests. Live cloud printing and server cover processing remain unverified.

A distinct user-authorized completed-job reference route requires explicit confirmation and original target, success, nozzle, material and mapping evidence. It identifies provider-reference verification and does not claim byte inspection or reslicing; ordinary file-print requirements remain unchanged.

## 2026-11-18 — Account inventory and lifecycle

Added read-only cloud filament inventory, exact unique RFID-to-tray matching and explicit Filament Manager account actions. Account-reported weight, location and printer telemetry remain distinct. Live catalogue writes remain unverified. Shared dashboard-resource ownership and signing-repair cleanup were serialized across entry lifecycles.

## 2026-11-16 — Project upload and guarded dispatch

Added immutable selected-plate inspection, verified internal 3MF transfer and optional separately authorized print dispatch. Fresh printer identity, idle, errors, queue and mapping checks guard project requests; ambiguous publication is held without automatic replay. These checks do not prove bed clearance or physical execution.

## 2026-11-13 to 2026-11-14 — Signed controls and drying telemetry

Extended experimental signed controls beyond the existing narrow fan scope with explicit consent, separate application and device trust, independent monitor/writer routing and persistent counters. A limited A1 fan test on both signed writer routes produced matching telemetry; other models and operations remain unverified.

Added coherent AMS 2 Pro and HT drying telemetry with receipt freshness and explicit unknowns. A separate private adaptive-drying experiment is not native integration functionality and does not establish filament dryness, completed drying or automatic signed actuation.
