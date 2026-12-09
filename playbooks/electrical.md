# Electrical engineering playbook (advisory)

Use project-specific scope, revisions, and client requirements first. This is a
checklist, not a rigid plan.

## Design basis
- Identify the governing code (NEC/IEC/local), service voltage, phases,
  frequency, and utility requirements.
- Confirm the latest single-line diagram, panel schedules, and utility
  correspondence; flag superseded ratings.

## Calculations
- Build the load schedule bottom-up: connected load, demand factors, and
  continuous-load 125% allowance.
- Size feeders and overcurrent protection from ampacity tables with ambient
  temperature, conductor count, and installation-method derating applied.
- Check voltage drop at the farthest load; verify starting voltage for motors.
- Check transformer/generator/UPS capacity and fault current against equipment
  ratings; coordinate protective devices.
- Verify grounding/bonding and available fault current assumptions.

## Coordination and documentation
- Cross-check panel schedules, drawings, and equipment schedules for the same
  rating; a mismatch is a finding, not a rounding error.
- Keep arc-flash and short-circuit studies consistent with the final settings.
- List every assumption that depends on utility or vendor data.

## Deliverables
- Put each result in the requested file/format and re-open it after writing.
- Show the table/code clause used for each ampacity or protection choice.
- Run an independent spot check on the largest feeder before finalizing.
