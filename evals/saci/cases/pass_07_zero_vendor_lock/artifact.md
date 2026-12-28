# Case pass_07_zero_vendor_lock

Implements TelemetryExportPort using stdlib HTTP client for OTLP/HTTP. Zero vendor SDKs added; trade-off: minimal retry logic; mitigated by bounded backoff.
