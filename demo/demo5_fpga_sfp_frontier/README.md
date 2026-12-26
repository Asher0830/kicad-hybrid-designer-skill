# Demo 5 routing frontier

This 120 × 85 mm board contract exercises the limits of automatic routing with a 484-ball FPGA, two SFP+ ports, and a shared DDR3 address bus with VTT. It is a preflight fixture.

Run the fixture with the pipeline. The command should exit with code 1 and write actionable diagnostics to the output directory.

```bash
python scripts/run_pipeline.py --spec demo/demo5_fpga_sfp_frontier/design.json --out-dir demo5_review
```

Review the package and DDR findings in reports/frontier_preflight.json. The check runs before placement and routing, and the design fails the export gate.
