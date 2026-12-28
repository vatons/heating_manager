# Example automations

[← Back to the README](../README.md)

For switching the boiler, see [Controlling the boiler](heating-demand.md#controlling-the-boiler).

## Boost Living Room When Arriving Home

```yaml
automation:
  - alias: "Boost Living Room on Arrival"
    triggers:
      - trigger: state
        entity_id: person.john
        to: "home"
    actions:
      - action: heating_manager.set_boost
        target:
          entity_id: climate.downstairs_living_room
        data:
          duration: 120
          temperature: 22
```

## Enable Away Mode When Everyone Leaves

```yaml
automation:
  - alias: "Away Mode When Empty"
    triggers:
      - trigger: state
        entity_id: group.all_persons
        to: "not_home"
        for: "00:30:00"
    actions:
      - action: heating_manager.set_mode
        data:
          mode: away

  - alias: "Schedule Mode When Someone Arrives"
    triggers:
      - trigger: state
        entity_id: group.all_persons
        to: "home"
    actions:
      - action: heating_manager.set_mode
        data:
          mode: schedule
```

## Morning Bedroom Boost on Workdays

```yaml
automation:
  - alias: "Morning Bedroom Boost"
    triggers:
      - trigger: time
        at: "06:00:00"
    conditions:
      - condition: time
        weekday:
          - mon
          - tue
          - wed
          - thu
          - fri
    actions:
      - action: heating_manager.set_boost
        target:
          entity_id: climate.upstairs_bedroom
        data:
          duration: 30
```

## Show Boost Status in UI

Create a template sensor to display boost status:

```yaml
template:
  - sensor:
      - name: "Living Room Boost Status"
        state: >
          {% if state_attr('climate.downstairs_living_room', 'boost')['temperature'] %}
            Boost active: {{ state_attr('climate.downstairs_living_room', 'boost')['time_remaining_minutes'] }} min remaining
          {% else %}
            Not boosted
          {% endif %}
```
