- tollbooth-dpyc 0.133.2 → 0.135.0. 0.134.0 adds a standard tool,
  `request_topup_url`, and a `GET /topup` route: an HTTPS link that answers 402
  with an L402 challenge over the standard `purchase_credits` invoice and
  credits the patron when it is paid. Its origin comes from the Oracle's
  registered `service_url` for this operator; without one the tool answers
  `topup_url_unavailable` before anything is invoiced. 0.135.0 makes the pricing
  constraints do what their schemas say: a global `periodic_refresh` limit now
  counts every patron's calls in its rolling `window_duration`;
  `surge_pricing` counts a rolling `window` (`15m`, `1h`, `24h`) instead of the
  current UTC hour; `happy_hour.max_discount` caps `percent_off` instead of
  taking a further flat amount off; and a coupon use is spent only when the
  coupon lowered the call's price. If a count a step needs can't be read, the
  call is refused without charging. No table change.
