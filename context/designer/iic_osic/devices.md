# SG13G2 devices

IHP SG13G2 is a 130 nm BiCMOS process: 1.2 V (LV, thin oxide) and 3.3 V (HV, thick oxide) MOSFETs, SiGe:C npn
HBTs, poly resistors, MIM capacitors, on a p substrate, with metals Metal1 to Metal5, TopMetal1 and TopMetal2.

The schematic symbols are in xschem's `sg13g2_pr/` library, the layout PCells in KLayout's `SG13_dev` library.
Values below are the symbols' templates and the PCells' declared defaults and limits (`Wmin`, `Lmin`), read from
the tools.

## MOSFETs

| Device | Symbol | Pins | Template | PCell | Limits | Models |
|---|---|---|---|---|---|---|
| LV NMOS | `sg13_lv_nmos` | D G S B | `w=0.15u l=0.13u ng=1 m=1` | `nmos` | W ≥ 0.15 µm, L ≥ 0.13 µm | `cornerMOSlv.lib` |
| LV PMOS | `sg13_lv_pmos` | D G S B | `w=0.15u l=0.13u ng=1 m=1` | `pmos` | W ≥ 0.15 µm, L ≥ 0.13 µm | `cornerMOSlv.lib` |
| HV NMOS | `sg13_hv_nmos` | D G S B | `w=0.3u l=0.45u ng=1 m=1` | `nmosHV` | W ≥ 0.30 µm, L ≥ 0.45 µm | `cornerMOShv.lib` |
| HV PMOS | `sg13_hv_pmos` | D G S B | | `pmosHV` | W ≥ 0.30 µm, L ≥ 0.40 µm | `cornerMOShv.lib` |
| RF MOS | `sg13_lv_rf_nmos`, `sg13_lv_rf_pmos`, `sg13_hv_rf_nmos`, `sg13_hv_rf_pmos` | | | `rfnmos`, `rfpmos`, `rfnmosHV`, `rfpmosHV` | rfnmos: W ≥ 0.39 µm | |

- `w` is the total width, `ng` the number of gate fingers, `m` the multiplier.
- The MOS PCells have parameters `w`, `l`, `ng`, `m` and `guardRingType` (default `none`).

## Bipolar

| Device | Symbol | Pins | PCell | Parameters |
|---|---|---|---|---|
| npn HBT | `npn13G2` | C B E S | `npn13G2` | `Nx` (emitters, default 1); PCell: `le` 0.9 µm, `we` 0.07 µm |
| npn HBT, variants | `npn13G2l`, `npn13G2v` | C B E S | `npn13G2L`, `npn13G2V` | PCell `we` 0.07 µm and 0.12 µm, `le` 1.0 µm |
| 5-terminal HBTs | `npn13G2_5t`, `npn13G2l_5t`, `npn13G2v_5t` | | | |
| pnp | `pnpMPA` | | `pnpMPA` | |

Models: `cornerHBT.lib` (`hbt_typ`, `hbt_bcs`, `hbt_wcs`).

## Resistors and capacitors

| Device | Symbol | Pins | Template | PCell | Sheet value / density |
|---|---|---|---|---|---|
| Silicided poly | `rsil` | P M | `w=0.5e-6 l=0.5e-6 m=1` | `rsil` | 7 Ω/sq |
| Poly | `rppd` | P M | `w=0.5e-6 l=0.5e-6 b=0 m=1` | `rppd` | 260 Ω/sq |
| High-resistive poly | `rhigh` | P M | `w=0.5e-6 l=0.96e-6 b=0 m=1` | `rhigh` | 1300 Ω/sq |
| MIM capacitor | `cap_cmim` | c0 c1 | `w=7.0e-6 l=7.0e-6 m=1` | `cmim` | 1.5 fF/µm² (W, L ≥ 1.14 µm) |
| RF MIM | `cap_rfcmim` | | | `rfcmim` | |
| MOM capacitors | `cap_cmomf`, `cap_cmomi` | | | `cmomf`, `cmomi` | |
| MOS varactor | `sg13_svaricap` | | | `SVaricap` | |
| MOS capacitors | `moscap_n`, `moscap_p` | | | `moscap_n`, `moscap_p` | moscap_n: W, L ≥ 1 µm |

- The resistor symbols compute their value from `w`, `l` and `b` (bends); the PCells take `R` and compute `l`
  (`Calculate='l'`). Minimum width 0.5 µm for all three.
- Models: `cornerRES.lib`, `cornerCAP.lib` (`*_typ`, `*_bcs`, `*_wcs`), varactors `cornerMOSCAP.lib`.

## Taps, rings, protection

| Device | Symbol | Pins | PCell | Use |
|---|---|---|---|---|
| Substrate tie | `ptap1` | P M | `ptap1` (`w`, `l` 0.78 µm) | ties the p substrate to the ground net: near every NMOS (DRC `LU.b`) |
| N-well tie | `ntap1` | P M | `ntap1` | ties an N-well to the supply net; each brings an nBuLay square, and two of them need 1.5 µm between those (DRC `NBL.b`) |
| Guard ring | | | `guard_ring` (`type`, `w`, `h`) | `type="psub"`: a p+ ring to the ground net, which LVS reads as a substrate tie, around NMOS devices in place of `ptap1`s. `type="nwell"`: an n+ ring to the supply net that fills its inside with N-well (and nBuLay), around PMOS devices in place of `ntap1`s; its side can be the supply rail. `w`, `h`: outer size, centred on the cell's origin; the ring is 0.3 µm wide, its contacts step 0.34 µm in from each corner and are mirror-symmetric when `w` − 0.3 µm is a multiple of 0.34 µm. Both tested together on one cell, 0.9 µm apart: DRC and LVS clean |
| Isolation box | `isolbox` | | `isolbox` | |
| Antenna diodes | `dantenna`, `dpantenna` | d0 d1 | `dantenna`, `dpantenna` | |
| ESD | `diodevdd_2kv`, `diodevdd_4kv`, `diodevss_2kv`, `diodevss_4kv`, `nmoscl_2`, `nmoscl_4` | | `esd` | |
| Schottky diode | `schottky_nbl1` | | `schottky` | |
| Inductors | `inductor`, `inductor3` | | `inductor2`, `inductor3` | |
| Bond pad | `bondpad` | | `bondpad` | |

Every symbol: `ls $PDK_ROOT/$PDK/libs.tech/xschem/sg13g2_pr/`; a symbol's template: place it in xschem and
`xschem getprop instance <inst>`. Every PCell: `pya.Library.library_by_name("SG13_dev", "sg13g2").layout().pcell_names()`.
