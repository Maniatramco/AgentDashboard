# Workshop dashboard: how screens are built

The dashboard follows the **Workshop design system**: https://claude.ai/artifact/4rrRd3pkFx6fDTVPbTNvtR
(its README is the brand book; each component has guidelines and a live preview).

1. Before changing any screen, read the design system's README and the components you will touch
   (Card, BentoCard, KpiTile, Meter, StatusPill, Button, SideMenu, TopBar...). Use its colours, fonts,
   buttons, cards and wording. Don't invent a new colour, size, button style or card.
   - dark first (bg #07050d) with one pink accent (#ff4fb8) per view, plus the light theme
   - Inter for text, Instrument Serif italic for the page subhead, JetBrains Mono for code, branches and versions
   - full-pill buttons at least 44px tall; cards with 20px radius; uppercase 12px section labels;
     meters turn to the danger colour at 85% or more
   - plain words: say what a thing is and what a click does
2. If a feature needs something the design system doesn't have, add it to the design system in the
   same piece of work (a component README and preview, and its styles).
3. Check it on a computer (1366px and wider) and a phone (390px), in dark and light, and attach those
   screenshots to the PR. End-to-end tests: `node e2e.js <screenshot dir> <tag>` from `tests`.
4. Show only real data. When something can't be reached, say so and show nothing in its place;
   there is no sample data.
