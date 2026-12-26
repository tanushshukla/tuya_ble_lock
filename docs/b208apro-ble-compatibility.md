# B208APRO Bluetooth compatibility review

The B208APRO uses the [monitor-only profile](../custom_components/tuya_ble_lock/device_profiles/0w6ulw3t.json). It permits battery and motor reports after authentication. [Lock and Unlock](lock-authorization.md) were added in 0.4.0b7, after this review. The motor reading describes the outside handle at the report time. It cannot establish current door position.

## Reference implementations

The following comparisons use pinned revisions. A text scan for `ICCSSI`, `B208APRO` and the product ID found no explicit match in the reviewed Python, JSON, YAML, Markdown, text and reStructuredText files (up to 2 MB each). A general-purpose driver could still support the device. None of these projects was installed or tested against a physical B208APRO during this review.

| Reference | Relevant behavior | Decision for the monitor |
| --- | --- | --- |
| timlaing/ha_tuya_ble · [connection profile](https://github.com/timlaing/ha_tuya_ble/blob/9195350a35147f2e8e775a5e0df28b287d86103a/custom_components/tuya_ble/tuya_ble/connection_profile.py#L67) and [cleanup](https://github.com/timlaing/ha_tuya_ble/blob/9195350a35147f2e8e775a5e0df28b287d86103a/custom_components/tuya_ble/tuya_ble/connection_cleanup.py#L61) | Selects characteristics per connection, bounds capacity negotiation and tracks discarded connections. | Keep the exact FD50 service, characteristic and property checks. Bound the subscription step too. Invalidate callbacks before closing an obsolete link. Keep the existing packet size until a device-specific test supports changing it. |
| timlaing/ha_tuya_ble · [diagnostics](https://github.com/timlaing/ha_tuya_ble/blob/9195350a35147f2e8e775a5e0df28b287d86103a/custom_components/tuya_ble/diagnostics.py#L143) | Distinguishes the security requirement from transport status and handles sensitive datapoints separately. | Use the existing failure-stage sensor to explain a required security mode. Keep raw advertisements, credentials and access events out of diagnostics. |
| ha-tuya-ble/ha_tuya_ble · [connection setup](https://github.com/ha-tuya-ble/ha_tuya_ble/blob/48a8e5efd166162332c0eeee42bd919e9f387398/custom_components/tuya_ble/tuya_ble/tuya_ble.py#L989) | Uses a cached Bleak client, an updated device callback and notification retry logic. | The existing monitor already uses the first two. Keep retries bounded and avoid adding a new subscription retry loop for a sleeping lock. |
| ShonP40/Tuya-BLE · [characteristic selection](https://github.com/ShonP40/Tuya-BLE/blob/ed773c2d92e11a19c951f64f93d186d361f372f9/custom_components/tuya_local_ble/tuya_ble/tuya_ble.py#L702) | Selects the GATT characteristics and subscribes before exchanging device information. | Retain the B208APRO allowlist. A shared service or category does not verify a command or a credential format for this model. |

## Security and deployment boundaries

The 0.4.0 beta includes experimental reconnect support from `feature/b208apro-security-v2`. It requires a matching credential pair on a single explicitly selected Bluetooth account. The pilot's official account cache did not supply that pair. A matching advertisement can rule out a classic login; it cannot authenticate a session. Without the required credentials the monitor stops before attempting V2 authentication. Keep existing registrations in place.

Keep the Smart Life binding and the existing Home Assistant entry. Installing multiple integrations that discover the same peripheral can lead to competing connections. The two `ha_tuya_ble` projects also share the `tuya_ble` domain. No additional component, private mobile login, patched app or credential store is part of this change.

The linked projects publish MIT licenses at the reviewed revisions. This review uses their design ideas and links to their sources; it imports no third-party source files. Any future redistribution of their code must retain the applicable copyright and permission notices.

Before enabling local monitoring on hardware, verify supported account authorization, an authenticated session, and a dated report on a single registered device. Credential changes require separate model-specific evidence and owner approval. See [monitoring and rollback](b208apro-support.md).
