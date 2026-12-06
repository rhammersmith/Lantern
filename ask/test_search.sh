#!/bin/bash
cd /srv/prepper/ask
/srv/prepper/venv/bin/python retrieve.py \
"My kid has a fever of 103, what should I do?" \
"How much water does a person need per day?" \
"How do I purify creek water with bleach?" \
"Signs of a heart attack" \
"How to treat a burn from boiling water" \
"Someone got stung by a bee and their throat is swelling" \
"How to tell if someone has hypothermia" \
"Is poison oak dangerous and how do I treat the rash?" \
"How do I can green beans safely?" \
"How long does rice last in storage?" \
"How do I start a fire without matches?" \
"How to build a shelter in the rain" \
"My car battery is dead, how do I jump start it?" \
"How to fix a flat bicycle tire" \
"How do I connect a solar panel to a battery?" \
"How can I use a ham radio in an emergency?" \
"What vegetables grow well in coastal California?" \
"What to do during an earthquake" \
"How to purify water after a wildfire" \
"How do I shut off the gas to my house?" \
"Dosage of ibuprofen for adults" \
"How to splint a broken arm" \
"What should I do if there is a tsunami warning?" \
"How do I prepare for a long power outage?" \
"What should be in an emergency kit?" \
"My dog ate chocolate, is that dangerous?" \
"My chickens stopped laying eggs" \
"How do I make soap from scratch?" \
"When should I plant tomatoes?" \
"How do I get my house ready for wildfire season?" \
"What should I pack if we have to evacuate for a fire?" \
"How do I keep my backyard chickens from getting sick?" \
"How do I set up a long distance point to point wifi link between two buildings?" \
"How do I set up a mesh network with OpenWrt routers?" \
"My Raspberry Pi won't boot, what should I check?" \
"How does DNS work?"  > /srv/prepper/logs/test_search.txt 2>&1
awk '/^###/{print; n=0; next} /^   - / && n<4 {print; n++}' /srv/prepper/logs/test_search.txt
grep -oE '\(([0-9]+) ms\)' /srv/prepper/logs/test_search.txt | tr -dc '0-9\n' | awk '{s+=$1; if($1>m)m=$1} END {printf "\naverage search time: %.1f s, slowest %.1f s\n", s/NR/1000, m/1000}'
