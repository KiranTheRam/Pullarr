# Series and release matching · 22 December 2026

The baseline was `1872369` on an isolated test server. These tests deliberately selected likely conflicts. The counts describe those cases and cannot estimate their frequency across users' libraries.

## Series folders

Seven live previews for different runs of Avengers, New Avengers and Avengers: Time Runs Out all suggested an existing series' folder. For a broader check, we took the top ComicVine result for each of 24 searches. The sample included ongoing series, reboots, independent books, crossovers and titles with punctuation. We built temporary folders using Pullarr's own naming rules and replayed the same cases on both revisions.

| Test | Baseline | Revised |
| --- | ---: | ---: |
| Wrong folder chosen when only another year of the same title existed | 18/19 | 0/19 |
| Wrong folder chosen when only a longer title existed | 20/20 | 0/20 |
| Correct publisher subfolder chosen over an undated folder at the root | 0/24 | 24/24 |
| Correct folder found when it was the only choice | 23/24 | 24/24 |

Each negative test used the first eligible non-regional alternative in up to 50 results. Five of the 24 searches also returned a different ComicVine ID with the same normalized name and year. Pullarr now suggests a suffix with the new ID when the default folder is already assigned. It checks reservations again when adding, including extra folders and nested paths. A scan leaves a missing custom destination alone. Existing records and files are unchanged by the upgrade.

## Library import

Each of ten synthetic publisher folders held two series with one PDF apiece. Names included 100 Bullets, 52, Batman Beyond 2.0 and Paper Girls. The baseline presented seven publishers as a single series each. Adding folder.jpg to every publisher raised that to ten. The revised importer returned all 20 series separately in both runs. Separate fixtures check genuine issue and volume subfolders.

## Release searches

We saved first-page GetComics results for 40 queries, including 16 using a standalone ampersand or the word “and”. Across those 16 queries the title filter accepted 34 of 150 results before and 55 after. Seven queries gained results, including Dungeons & Dragons: The Fallbacks, Power Man & Iron Fist and Pride & Prejudice. Ten of the 21 added results had issue numbers. All original matches across the 382 results were retained.

Counts include repeated listings. A title match still needs to pass issue, date and edition checks before an automatic grab. The source tests only read search results. Synthetic fixtures exercise linking, interactive search, monitor previews and rejection of spin-offs.
