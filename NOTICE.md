# Data attribution

This project redistributes real-time bus data obtained from Korea's public data
portal, **data.go.kr**, specifically the **TAGO** services provided by the
**Ministry of Land, Infrastructure and Transport (국토교통부, MOLIT)**:

- `국토교통부_(TAGO)_버스위치정보` (TAGO bus location information)
- `국토교통부_(TAGO)_버스노선정보` (TAGO bus route information)

**License:** data.go.kr lists these datasets as **이용허락범위: 제한 없음**
("scope of license: no restriction") — no 공공누리/KOGL type and no individual
conditions (개별조건) are attached. Use, redistribution, and derivative works
(such as this GTFS-RT conversion) are permitted. Attribution is not required by
the portal, but any feed published from this project includes it as a courtesy:

> Source: 국토교통부 (MOLIT) / TAGO, via data.go.kr.

**Caveats for deployers:**

- The authoritative terms are each dataset's detail page and its `활용가이드`
  (usage guide) document on data.go.kr at the time you deploy. Terms can change.
- If you redistribute commercially or at large scale, review the usage guide and,
  if anything is unclear, confirm with the provider (국토교통부 모빌리티총괄과) via
  the portal help line (1566-0025).
- You are responsible for staying within the quota of the key you register.

The **code** in this repository is separately licensed under MIT (see `LICENSE`).
The data license above governs the *feed output*, not the code.
