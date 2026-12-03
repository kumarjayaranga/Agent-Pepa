#!/bin/bash
# Virtual audio for WhatsApp calls. Safe to run again.
#  pepa_mic   : sink Pepa plays her voice into
#  pepa_src   : a real source made from pepa_mic's monitor = Chrome's microphone (Chrome hides monitor sources)
#  pepa_call  : sink Chrome plays the call into (record pepa_call.monitor to hear Kumar)
sinks=$(pactl list short sinks); srcs=$(pactl list short sources)
grep -q "\bpepa_mic\b" <<<"$sinks" || pactl load-module module-null-sink sink_name=pepa_mic sink_properties=device.description=PepaVoice >/dev/null
grep -q "\bpepa_call\b" <<<"$sinks" || pactl load-module module-null-sink sink_name=pepa_call sink_properties=device.description=PepaCall >/dev/null
grep -q "\bpepa_src\b" <<<"$srcs" || pactl load-module module-remap-source master=pepa_mic.monitor source_name=pepa_src source_properties=device.description=PepaMicrophone >/dev/null
pactl list short sources | grep -E "pepa_"
