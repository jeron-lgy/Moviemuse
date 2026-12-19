# MovieMuse Worker UI Design QA

## Comparison target

- Source visual truth:
  - Overview: `C:\Users\xianka\AppData\Local\Temp\codex-clipboard-2eef0e55-3960-4fd2-ad06-7a66c4533d52.png`
  - Models: `C:\Users\xianka\AppData\Local\Temp\codex-clipboard-39df167e-2638-4b25-99d2-14746ff32be2.png`
  - Activity: `C:\Users\xianka\AppData\Local\Temp\codex-clipboard-25827c12-470a-41c4-9e99-b9ffd447cc7b.png`
- Browser-rendered implementation:
  - `.tmp-worker-ui-qa/std-overview-final.png`
  - `.tmp-worker-ui-qa/std-models-final.png`
  - `.tmp-worker-ui-qa/std-activity-final.png`
  - `.tmp-worker-ui-qa/4k150-overview-final.png`
  - `.tmp-worker-ui-qa/4k150-activity-final.png`
- Combined source/implementation evidence:
  - `.tmp-worker-ui-qa/compare-overview-final.png`
  - `.tmp-worker-ui-qa/compare-models-final.png`
  - `.tmp-worker-ui-qa/compare-activity-final.png`
  - `.tmp-worker-ui-qa/compare-overview-focus-final.png`
- Typography reference: PicList renderer uses a 14 px root size, 1.5 line height, system font stack, 12 px secondary labels, and 16–32 px spacing increments. This is treated as the user's requested density override, not as a pixel-identical layout target.
- Local state: `/worker?demo=1`, Overview / Models / Activity, dark theme, populated task and download states.
- Viewports: 1487 × 1058 CSS px for direct fidelity comparison; 2560 × 1440 CSS px to represent a 3840 × 2160 display at Windows 150% scaling.
- Source pixels: 1487 × 1058 for every source image.
- Implementation pixels: 1487 × 1058 for direct comparisons; 2560 × 1440 for 4K/150% validation.
- Density normalization: none required; source and implementation were compared at identical pixel dimensions and 1× density.

## Final comparison

### Full-view evidence

- Information architecture and region proportions match the source: 66 px top bar, 244 px sidebar, fixed desktop content origin, three navigation destinations, and the same card/table order. The content frame now grows responsively to a 1880 px cap on wide screens.
- Overview preserves the source hierarchy and above-the-fold composition: status banner, GPU/system pair, current work, read-only effective configuration, and diagnostics all fit without viewport overflow.
- Models preserves the storage summary, five-row model inventory, download-progress card, and controller-activation guidance.
- Activity preserves counts, filters, six-row task table, expanded failed-task details, and read-only scheduling guidance.

### Focused region evidence

- The model inventory and download-progress region were inspected in the original-resolution combined image. Model capacity precision, semantic dots, verification icons, action grouping, progress value, and controller guidance match the source treatment.
- The Activity failed row and expanded detail panel were inspected in the original-resolution combined image. Column alignment, semantic colors, error copy, action placement, and panel height are consistent with the source.
- The Overview current-work and diagnostics regions were inspected in the original-resolution combined image. Progress bars, icon family, read-only labels, and primary/secondary actions maintain the source hierarchy.
- A focused Overview crop was added because the requested typography change is easiest to judge around the title, status strip, GPU card, and system-health card.

## Required fidelity surfaces

- Fonts and typography: the system stack now follows PicList's lightweight approach, with a 14 px root, 12–13 px supporting text, 16 px card headings, 26 px page headings, 1.5 base line height, tight heading tracking, and normal Chinese body tracking. This is intentionally smaller than the original screenshots per the latest user request. Long activity names truncate within the task column without colliding with the type column.
- Spacing and layout rhythm: card padding remains mostly 16–24 px while text is smaller, preserving breathable whitespace instead of compressing every region. The 1880 px wide-screen cap fills substantially more of a 4K/150% viewport without creating oversized full-width rows. All tested routes have no horizontal overflow at 1487 × 1058 or 2560 × 1440.
- Colors and visual tokens: MovieMuse coral, dark panels, muted text, border values, and blue/green/amber/red state colors match the supplied visual direction and reuse the existing MovieMuse token palette.
- Image quality and asset fidelity: the Worker now bundles a 96 px transparent export of the real MovieMuse mark (12.44 kB) instead of the pink-background Android tile. All other visible symbols use one Lucide icon family; no placeholder, emoji, CSS-art, or handcrafted SVG substitutes are present.
- Copy and content: static Chinese copy matches the selected visuals and consistently states that settings and model activation are controlled by MovieMuse. The Worker exposes no duplicate settings or Unraid monitoring language.
- Accessibility and interaction: semantic buttons, alt text, keyboard focus styling, readable contrast, and practical desktop targets are present. Navigation, filters, task expansion, diagnostics copy, model actions, and download controls were exercised.

## Comparison history

### Pass 1 — blocked

- [P1] Activity filenames could overflow into the Type column.
- [P2] Expanded failure details were visibly shorter than the source and changed the lower-page rhythm.
- [P2] Model rows used incorrect Available/Not downloaded states, size precision, verification colors, and action combinations.
- [P2] The centered 1160 px page container shifted the content origin and introduced avoidable scrollbar/crop differences.

Fixes made:

- Added an inner truncation target and grid min-width constraints; reduced dense task-row text to the source scale.
- Matched the expanded detail height and action placement.
- Corrected model state semantics, capacity formatting, verification icon colors, and row actions.
- Changed the desktop page to a 1175 px left-aligned content frame and removed excess bottom padding.

### Pass 2 — passed

- Post-fix screenshots were captured at the same state and exact 1487 × 1058 dimensions.
- Original-resolution combined comparisons show no remaining actionable P0/P1/P2 difference.
- Residual dynamic timestamp differences and minor platform font antialiasing are expected runtime variance and do not affect layout or hierarchy.

### Pass 3 — PicList density and 4K validation — passed

- The requested PicList-like typography was applied without changing the MovieMuse color system or application structure.
- The first post-change comparison exposed a visible pink square behind the top-left MovieMuse mark. The source uses a transparent mark, so this was classified as a P2 asset mismatch.
- Replaced the Android launcher tile with a lightweight transparent 96 px MovieMuse asset and rebuilt the Worker bundle.
- Recaptured all three 1487 × 1058 routes and Overview/Activity at 2560 × 1440. The final combined images show the corrected transparent mark, intended smaller type scale, consistent whitespace, and no actionable P0/P1/P2 difference.

## Functional evidence

- Browser navigation: Activity → Models through the visible sidebar; direct route checks covered Overview, Models, and Activity.
- Activity filters: Running reduced six visible rows to two; All restored all six.
- Model action: demo download action produced the expected non-mutating toast.
- Console: no error messages in the final run.
- API smoke check: `/api/worker/status` returned online hardware/task data; `/api/worker/models` returned five models and controller ownership.
- Responsive checks: all three routes remained within the viewport at 1487 × 1058; Overview and Activity measured 1880 px content width with no horizontal overflow at the 2560 × 1440 logical viewport used for 4K/150%.

final result: passed
