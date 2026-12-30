# Weather card layout

The structured report renders at 1800 pixels wide. Current temperature leads the
header, with precipitation and wind beside it. When recent hourly history and
upcoming hourly forecasts are both present for today, they merge onto one
continuous hourly timeline (past hours shaded on the left, a dashed "Now"
divider at the report time, and upcoming hours on the right), followed by daily
forecasts. Alerts and two compact source/status lines remain at the bottom. The
separate conversational briefing is unchanged.

The compact layout keeps temperature full width (incorporating dew point and
other Celsius thermal references as dashed lines), pairs precipitation and wind
in separate, aligned panels without conflating units or axes, and packs
secondary panels into 2- or 3-column rows. Zero-only auxiliary breakdowns
(such as all-zero snowfall or zero thunderstorm probability) are omitted so
cards stay compact and readable; low-variation metrics (narrow humidity,
low precipitation probability, visibility, UV, pressure and light rainfall) use
bounded automatic Y-axis scaling instead of flat-lining against fixed extremes.
Temperature endpoints use 34-pixel bold type, time headers 30-pixel type and
numeric axes 28-pixel type. Current readings start at 82 pixels and shrink to fit
the complete value rather than truncating a large number. Hourly axes separate
time and date onto two lines; wind bearings occupy their own compact strip.

This layout uses the existing configured services. No Windy key, paid integration
or additional weather request is enabled by this visual update. Windy's testing
Point Forecast keys return shuffled/modified data and must not supply real weather
reports; professional Point Forecast and Map Forecast are separate products:
<https://api.windy.com/point-forecast/pricing> and
<https://api.windy.com/map-forecast/pricing>.

- Daily temperature uses vertical floating minimum/maximum columns, with dates
  along the horizontal axis. Reported apparent temperature remains a separate
  diamond on the Celsius scale. Hourly temperature uses the same vertical layout:
  actual/feels-like readings keep their own endpoint colours and names, while
  single readings remain points. These pairs are not invented hourly extrema.
- Rainfall columns and precipitation/thunderstorm probability lines share time
  positions, with independently labelled millimetre and percentage axes. Rain,
  showers and total precipitation are not summed or stacked as independent totals.
- Wind and gusts share a speed scale; bearing samples remain discrete and are
  never connected across north. Humidity/cloud cover and the two pressure series
  share like-unit panels. UV and visibility use separate labelled axes.
- Missing samples remain missing, real time gaps break lines, and repeated DST
  hours use distinct instants. One-sided daily temperatures remain single points.
- Legends and supporting text wrap for translated labels; sparse reports omit
  empty chart sections. The existing single-topic chart commands remain available.
- Time/date headers, temperature endpoints, current readings and section titles
  use bold faces. Local vector condition icons accompany the temperature columns;
  explicit provider day/night flags distinguish sun and moon. Missing conditions
  use a neutral mark. Icons never infer clear weather from zero or missing rain.
- Hourly condition codes remain paired with the provider supplying their weather
  description. Raster supersampling improves glyphs, rounded borders and column
  edges without interpolating, smoothing or replacing any measurement. Final
  width stays 1800 pixels; long reports use a bounded working raster.

Offline preview with entirely synthetic data:

```powershell
python tools/preview_weather_dashboard.py --output backup/weather-preview.png
```

The preview imports no live bot state, calls no services and reads no user data.
