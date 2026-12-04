import asyncio
from unittest.mock import Mock, call

import pytest
from paho.mqtt.client import Client
from pydantic import ValidationError

from config import AppConfig
from doorbell import Registry
from ha_mqtt_discoverable import DeviceInfo
from mqtt import MQTTHandler
from mqtt_input import MQTTInput
from sdk.hcnetsdk import NET_DVR_VIDEO_INTERCOM_ALARM, VideoInterComAlarmType
from sdk.utils import SDKError


IP = '192.0.2.20'
DOORBELL = {'name': 'Outdoor', 'ip': IP, 'username': 'user', 'password': 'example'}


def test_sip_configuration(monkeypatch):
    assert not AppConfig(system={}, doorbells=[DOORBELL]).sip.enabled
    monkeypatch.setenv('SIP__ENABLED', 'true')
    monkeypatch.setenv('SIP__PORT', '15060')
    config = AppConfig(system={}, doorbells=[DOORBELL])
    assert config.sip.enabled
    assert config.sip.port == 15060
    assert config.sip_peer_ips() == {IP}
    config = AppConfig(system={}, sip={'enabled': True, 'allowed_ips': [IP]})
    assert config.sip_peer_ips() == {IP}
    config = AppConfig(system={}, doorbells=[DOORBELL], sip={'enabled': True, 'call_state': True})
    assert config.sip.call_state


@pytest.mark.parametrize('sip', [
    {'enabled': True, 'port': 0},
    {'enabled': True, 'bind_address': '::'},
    {'enabled': True, 'allowed_ips': ['example.test']},
    {'enabled': True},
    {'enabled': True, 'call_state': True, 'allowed_ips': [IP]},
])
def test_invalid_sip_configuration(sip):
    with pytest.raises(ValidationError):
        AppConfig(system={}, sip=sip)


@pytest.fixture
def mqtt_entities(mocker):
    doorbell = Mock()
    doorbell._config = AppConfig.Doorbell(**DOORBELL, call_state_poll=15)
    doorbell.get_num_outputs.return_value = 0
    mocker.patch('mqtt.extract_device_info', return_value=DeviceInfo(name='Outdoor', identifiers='123'))
    mocker.patch('mqtt.get_shared_client', return_value=Client())
    mocker.patch('mqtt.Sensor', side_effect=lambda *args: Mock())
    mocker.patch('mqtt._register_reconnect_handler')
    return doorbell, AppConfig.MQTT(host='localhost')


def test_sip_owns_mqtt_call_state_but_sdk_still_publishes_button(mqtt_entities):
    doorbell, config = mqtt_entities
    handler = MQTTHandler(config, Registry({0: doorbell}), {IP: 'idle'})
    assert not handler._call_sensor_tasks
    sensor = handler._sensors[doorbell]['call']

    alarm = NET_DVR_VIDEO_INTERCOM_ALARM()
    alarm.byAlarmType = VideoInterComAlarmType.DOORBELL_RINGING
    alarm.byDevNumber[0] = ord('2')

    async def sdk_alarm():
        await handler.video_intercom_alarm(doorbell, 0, None, alarm, 0, None)

    asyncio.run(sdk_alarm())
    sensor.set_attributes.assert_called_once_with({'device_number': '2'})
    handler.set_sip_call_state(IP, 'ringing')
    handler.set_sip_call_state(IP, 'ringing')
    alarm.byAlarmType = VideoInterComAlarmType.DISMISS_INCOMING_CALL
    asyncio.run(sdk_alarm())
    assert sensor.set_state.call_args_list == [call('idle'), call('ringing')]
    handler.set_sip_call_state(IP, 'idle')
    handler.set_sip_call_state(IP, 'idle')
    assert sensor.set_state.call_args_list == [call('idle'), call('ringing'), call('idle')]


def test_discovery_uses_pending_sip_state_and_keeps_existing_entities(mqtt_entities):
    doorbell, config = mqtt_entities
    registry = Registry()
    handler = MQTTHandler(config, registry, {IP: 'idle'})
    handler.set_sip_call_state(IP, 'ringing')
    registry[0] = doorbell
    handler.add_doorbells(registry)
    sensor = handler._sensors[doorbell]['call']
    handler.add_doorbells(registry)
    assert handler._sensors[doorbell]['call'] is sensor
    sensor.set_state.assert_called_once_with('ringing')
    handler.set_sip_call_state(IP, 'idle')
    assert sensor.set_state.call_args_list == [call('ringing'), call('idle')]


def test_manual_isapi_keeps_button_data_without_changing_sip_state(mqtt_entities):
    doorbell, config = mqtt_entities
    handler = MQTTHandler(config, Registry({0: doorbell}), {IP: 'ringing'})
    sensor = handler._sensors[doorbell]['call']
    button = Mock()
    mqtt_input = MQTTInput.__new__(MQTTInput)
    mqtt_input._sensors = {doorbell: {'call_status': button}}
    mqtt_input._get_doorbell_from_args = Mock(return_value=doorbell)
    doorbell._call_isapi.return_value = '{"CallStatus":{"status":"idle"}}'
    mqtt_input._call_status_callback(None, doorbell, None)
    button.set_attributes.assert_called_once_with({'CallStatus': {'status': 'idle'}})
    sdk = Mock()
    sdk.NET_DVR_GetLastError.return_value = 5
    sdk.NET_DVR_GetErrorMsg.return_value = b'error'
    doorbell._call_isapi.side_effect = SDKError(sdk, 'error')
    mqtt_input._call_status_callback(None, doorbell, None)
    assert button.set_attributes.call_count == 2
    sensor.set_state.assert_called_once_with('ringing')
