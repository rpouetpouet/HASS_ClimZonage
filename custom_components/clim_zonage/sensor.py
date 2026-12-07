"""Capteurs de diagnostic du zonage — la lecture de ce que fait le cerveau."""

from __future__ import annotations

import datetime

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import UnitOfTemperature
from homeassistant.helpers.entity import DeviceInfo, EntityCategory
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, NAME, STRATEGY_GENERATOR, STRATEGY_REMOTE
from .coordinator import ZonageCoordinator


async def async_setup_entry(hass, entry, async_add_entities):
    coordinator: ZonageCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        [
            OpenVentsSensor(coordinator, entry),
            EngineSetpointSensor(coordinator, entry),
            VirtualTempSensor(coordinator, entry),
            DemandingZonesSensor(coordinator, entry),
            StrategySensor(coordinator, entry),
            SondesIndisponiblesSensor(coordinator, entry),
            ProchainCycleSensor(coordinator, entry),
        ]
    )


class _Base(CoordinatorEntity[ZonageCoordinator], SensorEntity):
    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator, entry, key: str):
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=NAME,
            manufacturer="rpouetpouet",
            model="Zonage gainable réversible",
        )


class OpenVentsSensor(_Base):
    _attr_name = "Bouches ouvertes"
    _attr_icon = "mdi:air-filter"
    _attr_native_unit_of_measurement = "bouches"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry, "bouches_ouvertes")

    @property
    def native_value(self) -> int | None:
        return self.coordinator.data.open_vents if self.coordinator.data else None

    @property
    def extra_state_attributes(self) -> dict:
        data = self.coordinator.data
        if not data:
            return {}
        return {
            "zones_ouvertes": [
                z["name"] for z in data.zones.values() if z.get("open")
            ],
            "clapets_ouverts": {
                z["name"]: z.get("clapets_ouverts", 0)
                for z in data.zones.values()
                if z.get("open")
            },
            "comptage": "clapets physiques (la salle à manger en a deux)",
        }


class EngineSetpointSensor(_Base):
    _attr_name = "Consigne moteur"
    _attr_icon = "mdi:thermostat"
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry, "consigne_moteur")

    @property
    def native_value(self) -> float | None:
        return self.coordinator.data.engine_setpoint if self.coordinator.data else None


class VirtualTempSensor(_Base):
    _attr_name = "Température déportée"
    _attr_icon = "mdi:home-thermometer"
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_state_class = SensorStateClass.MEASUREMENT

    # Le pont CN105 n'écoute que les `state_changed` de HA, et HA ne réécrit
    # pas un état identique (core.py : `same_state and same_attr` → return).
    # Une déportée stable plus de `remote_temperature_timeout` (15 min sur la
    # Master) faisait donc expirer le watchdog du pont, qui rendait la main à
    # la sonde interne de l'unité — sans message. Cet attribut avance par pas
    # de 5 min : il force un `state_changed` bien avant le timeout (le pont
    # repousse alors la même valeur, sans écriture supplémentaire sur le bus
    # CN105), sans mentir sur la mesure ni noyer le recorder (~288 lignes/jour).
    HEARTBEAT_S = 300

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry, "temperature_deportee")

    @property
    def native_value(self) -> float | None:
        if not self.coordinator.data:
            return None
        value = self.coordinator.data.virtual_temp
        return round(value, 1) if value is not None else None

    @property
    def _heartbeat(self) -> str | None:
        """Horodatage qui n'avance que par pas de HEARTBEAT_S."""
        last = getattr(self.coordinator, "last_cycle", None)
        if last is None:
            return None
        stamp = int(last.timestamp() // self.HEARTBEAT_S) * self.HEARTBEAT_S
        return datetime.datetime.fromtimestamp(stamp, datetime.UTC).isoformat()

    @property
    def extra_state_attributes(self) -> dict:
        data = self.coordinator.data
        if data is not None and not data.active:
            return {
                "methode": "aucune température envoyée à l'unité",
                "usage": (
                    "un 0 est publié quelques secondes pour faire arrêter le keep-alive "
                    "du pont : l'unité reprend le thermostat de la télécommande filaire"
                ),
                "mode_systeme": self.coordinator.system_mode,
                "maj": self._heartbeat,
            }
        return {
            "methode": "zones en demande uniquement (la plus froide en chaud, la plus chaude en froid)",
            "usage": "à envoyer au gainable via remote_temperature_source (stratégie déportée)",
            "maj": self._heartbeat,
        }


class DemandingZonesSensor(_Base):
    _attr_name = "Zones en demande"
    _attr_icon = "mdi:home-lightning-bolt"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry, "zones_en_demande")

    @property
    def native_value(self) -> int | None:
        data = self.coordinator.data
        if not data:
            return None
        return sum(1 for z in data.zones.values() if z.get("demand"))

    @property
    def extra_state_attributes(self) -> dict:
        data = self.coordinator.data
        if not data:
            return {}
        return {
            "zones": [z["name"] for z in data.zones.values() if z.get("demand")],
            "mode": data.mode,
            "feu": data.fire,
            "cheminee_assure_le_chauffage": data.fire_takeover,
            "systeme_actif": data.active,
            "systeme_mode": self.coordinator.system_mode,
        }


class StrategySensor(_Base):
    """Stratégie réellement appliquée au moteur (et repli éventuel)."""

    _attr_name = "Stratégie moteur"
    _attr_icon = "mdi:source-branch"

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry, "strategie")

    @property
    def native_value(self) -> str | None:
        if not self.coordinator.data:
            return None
        return self.coordinator.data.strategy or None

    @property
    def extra_state_attributes(self) -> dict:
        data = self.coordinator.data
        if not data:
            return {}
        demande = self.coordinator.options.get("strategy")
        return {
            "strategie_demandee": demande,
            # En Manuel / Arrêt il n'y a pas de stratégie moteur : ce n'est pas
            # un repli, donc on n'allume pas l'indicateur.
            "repli_actif": data.strategy in (STRATEGY_GENERATOR, STRATEGY_REMOTE)
            and demande != data.strategy,
            # 0 n'est pas une température : c'est le signal « pas de température
            # externe » envoyé au pont. On ne le compte donc pas comme disponible.
            "temperature_deportee_disponible": data.virtual_temp not in (None, 0.0),
            "consigne_envoyee": data.engine_setpoint,
        }


class SondesIndisponiblesSensor(_Base):
    """Nombre de sondes essentielles muettes, avec le détail des minutes écoulées."""

    _attr_name = "Sondes indisponibles"
    _attr_icon = "mdi:thermometer-alert"
    _attr_native_unit_of_measurement = "sondes"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry, "sondes_indisponibles")

    @property
    def native_value(self) -> int:
        return len(self.coordinator.sensor_ko) + len(self.coordinator.sensor_figes)

    @property
    def extra_state_attributes(self) -> dict:
        coord = self.coordinator
        return {
            "mode": coord.watchdog,
            "sondes_suivies": coord.sensor_total,
            "indisponibles": sorted(coord.sensor_ko),
            "figees": sorted(coord.sensor_figes),
            "detail": coord.sensor_ko,
        }


class ProchainCycleSensor(_Base):
    """Échéance à laquelle un clapet pourra bouger.

    Ce n'est pas le prochain tour de boucle (qui a lieu toutes les 30 s) mais le
    **premier instant où un mouvement est réellement possible** : si un clapet
    est sous verrou `min_cycle` (20 min), c'est l'expiration du plus proche
    verrou ; si aucun n'est verrouillé, c'est le prochain tour.

    Horodatage : Home Assistant l'affiche en temps relatif (« dans 8 min »).
    """

    _attr_name = "Prochaine fenêtre clapet"
    _attr_icon = "mdi:timer-sand"
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry, "prochain_cycle")

    @property
    def native_value(self):
        return self.coordinator.next_damper_window or self.coordinator.next_cycle

    @property
    def extra_state_attributes(self) -> dict:
        coord = self.coordinator
        maintenant = coord.last_cycle
        min_cycle_s = float(coord.options.get("min_cycle") or 0)
        zones = {}
        for zone in coord.zones:
            dernier = coord._last_toggle_wall.get(zone.uid)
            if dernier is None:
                zones[zone.name] = {"debloque_dans_s": 0, "verrouille": False}
                continue
            deblocage = dernier + datetime.timedelta(seconds=min_cycle_s)
            reste = (deblocage - maintenant).total_seconds() if maintenant else 0
            zones[zone.name] = {
                "debloque_dans_s": max(0, round(reste)),
                "verrouille": reste > 0,
            }
        return {
            "periode_s": coord.cycle_seconds,
            "min_cycle_s": min_cycle_s,
            "prochain_tour": coord.next_cycle.isoformat() if coord.next_cycle else None,
            "derniere_boucle": maintenant.isoformat() if maintenant else None,
            "zones": zones,
        }
