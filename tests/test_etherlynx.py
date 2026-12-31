"""Tests für das EtherLynx-Protokollmodul."""
import asyncio
import errno
import struct
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.danfoss_tlx.etherlynx import (
    ETHERLYNX_DATA_OFFSET,
    ETHERLYNX_HEADER_SIZE,
    MODULE_COMM_BOARD,
    TLX_PARAMETERS,
    DanfossEtherLynx,
    DataType,
    EtherLynxError,
    Flag,
    MessageID,
    ParameterDef,
    _build_header,
    _pad_serial,
    _parse_value,
    _response_matches,
    build_get_parameters_packet,
    build_ping_packet,
    parse_parameter_response,
    parse_ping_response,
)

# ============================================================================
# _EtherLynxProtocol Tests
# ============================================================================


class TestEtherLynxProtocol:
    @pytest.mark.asyncio
    async def test_send_receive_returns_response(self):
        from custom_components.danfoss_tlx.etherlynx import _EtherLynxProtocol
        protocol = _EtherLynxProtocol()
        mock_transport = MagicMock()
        protocol.connection_made(mock_transport)

        async def deliver():
            await asyncio.sleep(0)
            protocol.datagram_received(b"hello", ("127.0.0.1", 48004))

        asyncio.create_task(deliver())
        result = await protocol.send_receive(b"ping", timeout=1.0)
        assert result == b"hello"

    @pytest.mark.asyncio
    async def test_send_receive_timeout(self, caplog):
        from custom_components.danfoss_tlx.etherlynx import _EtherLynxProtocol
        protocol = _EtherLynxProtocol()
        mock_transport = MagicMock()
        protocol.connection_made(mock_transport)

        result = await protocol.send_receive(b"ping", timeout=0.01)
        assert result is None
        assert "Timeout" in caplog.text
        assert "UDP-Anfrage abgelehnt" not in caplog.text

    @pytest.mark.asyncio
    async def test_send_receive_refused_logs_etherlynx_hint(self, caplog):
        from custom_components.danfoss_tlx.etherlynx import _EtherLynxProtocol
        protocol = _EtherLynxProtocol()
        transport = MagicMock()
        protocol.connection_made(transport)
        transport.sendto.side_effect = lambda _: protocol.error_received(
            ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused")
        )

        result = await protocol.send_receive(b"ping", timeout=1.0)

        assert result is None
        assert "UDP-Anfrage abgelehnt" in caplog.text
        assert "TLX Pro/Pro+" in caplog.text
        assert "Firewall" in caplog.text

    @pytest.mark.asyncio
    async def test_send_receive_propagates_transport_error(self, caplog):
        from custom_components.danfoss_tlx.etherlynx import _EtherLynxProtocol
        protocol = _EtherLynxProtocol()
        protocol.connection_made(MagicMock())

        async def inject_error():
            await asyncio.sleep(0)
            protocol.error_received(OSError("Netzwerk nicht erreichbar"))

        asyncio.create_task(inject_error())
        result = await protocol.send_receive(b"ping", timeout=1.0)
        assert result is None
        assert "Socket-Fehler" in caplog.text
        assert "UDP-Anfrage abgelehnt" not in caplog.text

    @pytest.mark.asyncio
    async def test_send_receive_drops_non_matching_datagram(self):
        """Ein nicht passendes Datagramm wird verworfen, das passende geliefert.

        Deckt den Korrelationspfad ab, den die gemockten read_*-Tests nicht
        durchlaufen (verspätete/fremde Pakete dürfen nicht falsch zugeordnet
        werden).
        """
        from custom_components.danfoss_tlx.etherlynx import _EtherLynxProtocol
        protocol = _EtherLynxProtocol()
        protocol.connection_made(MagicMock())

        async def deliver():
            await asyncio.sleep(0)
            protocol.datagram_received(b"WRONG", ("127.0.0.1", 48004))
            protocol.datagram_received(b"RIGHT", ("127.0.0.1", 48004))

        asyncio.create_task(deliver())
        result = await protocol.send_receive(
            b"req", timeout=1.0, validate=lambda d: d == b"RIGHT"
        )
        assert result == b"RIGHT"

    @pytest.mark.asyncio
    async def test_send_receive_times_out_when_only_non_matching(self):
        """Kommen nur nicht passende Datagramme, läuft der Timeout ab → None."""
        from custom_components.danfoss_tlx.etherlynx import _EtherLynxProtocol
        protocol = _EtherLynxProtocol()
        protocol.connection_made(MagicMock())

        async def deliver():
            await asyncio.sleep(0)
            protocol.datagram_received(b"WRONG", ("127.0.0.1", 48004))

        asyncio.create_task(deliver())
        result = await protocol.send_receive(
            b"req", timeout=0.05, validate=lambda d: d == b"RIGHT"
        )
        assert result is None


# ============================================================================
# _response_matches Tests
# ============================================================================


class TestResponseMatches:
    def _resp(self, message_id: int, transaction: int, response: bool = True) -> bytes:
        header = bytearray(ETHERLYNX_HEADER_SIZE)
        if response:
            header[37] = Flag.RESPONSE
        header[38] = transaction
        header[39] = message_id
        return bytes(header)

    def test_matches_when_msgid_and_transaction_echo(self):
        data = self._resp(MessageID.GET_SET_PARAMETER, 0x4A)
        assert _response_matches(data, MessageID.GET_SET_PARAMETER, 0x4A) is True

    def test_rejects_wrong_transaction(self):
        data = self._resp(MessageID.GET_SET_PARAMETER, 0x4A)
        assert _response_matches(data, MessageID.GET_SET_PARAMETER, 0x4B) is False

    def test_rejects_wrong_message_id(self):
        data = self._resp(MessageID.PING, 0x01)
        assert _response_matches(data, MessageID.GET_SET_PARAMETER, 0x01) is False

    def test_rejects_request_packet(self):
        data = self._resp(MessageID.GET_SET_PARAMETER, 0x4A, response=False)
        assert _response_matches(data, MessageID.GET_SET_PARAMETER, 0x4A) is False

    def test_rejects_too_short(self):
        assert _response_matches(b"\x00" * 10, MessageID.PING, 0) is False


# ============================================================================
# _pad_serial Tests
# ============================================================================


class TestPadSerial:
    def test_normal_serial(self):
        result = _pad_serial("ABC123", 12)
        assert len(result) == 12
        assert result[:6] == b"ABC123"
        assert result[6] == 0  # null-terminator
        assert result[7:] == b'\x00' * 5

    def test_empty_serial(self):
        result = _pad_serial("", 12)
        assert len(result) == 12
        assert result[0] == 0  # null-terminator
        assert result == b'\x00' * 12

    def test_exact_fit(self):
        # 11 chars + null-terminator = 12
        result = _pad_serial("12345678901", 12)
        assert len(result) == 12
        assert result[:11] == b"12345678901"
        assert result[11] == 0

    def test_overflow_truncated(self):
        # 12+ chars: encoded is 13 bytes (12 chars + null), ljust to 12 keeps 13
        result = _pad_serial("123456789012", 12)
        # encoded = b"123456789012\x00" (13 bytes), ljust(12) = still 13
        assert result[:12] == b"123456789012"
        assert result[12] == 0

    def test_different_length(self):
        result = _pad_serial("AB", 24)
        assert len(result) == 24
        assert result[:2] == b"AB"
        assert result[2] == 0


# ============================================================================
# _build_header Tests
# ============================================================================


class TestBuildHeader:
    def test_header_size_is_52_bytes(self):
        header = _build_header("SRC", "DST", 0x00, 0, 0x01, 0)
        assert len(header) == ETHERLYNX_HEADER_SIZE

    def test_source_serial_placement(self):
        header = _build_header("HA_MASTER", "", 0, 0, 1, 0)
        # Bytes 0-11: source serial
        source = header[0:12]
        assert source[:9] == b"HA_MASTER"
        assert source[9] == 0

    def test_dest_serial_placement(self):
        header = _build_header("SRC", "TLX123", 0, 0, 1, 0)
        # Bytes 12-35: dest serial (24 bytes)
        dest = header[12:36]
        assert dest[:6] == b"TLX123"
        assert dest[6] == 0

    def test_flags_byte(self):
        flags = Flag.FB | Flag.RES_NEEDED  # 0x28
        header = _build_header("S", "D", flags, 0, 1, 0)
        assert header[37] == 0x28

    def test_transaction_byte(self):
        header = _build_header("S", "D", 0, 42, 1, 0)
        assert header[38] == 42

    def test_message_id_byte(self):
        header = _build_header("S", "D", 0, 0, MessageID.PING, 0)
        assert header[39] == 0x01

    def test_data_length_big_endian(self):
        header = _build_header("S", "D", 0, 0, 1, 256)
        # Bytes 40-43: data length big-endian
        length = struct.unpack('>I', header[40:44])[0]
        assert length == 256

    def test_remaining_fields_zero(self):
        header = _build_header("S", "D", 0, 0, 1, 0)
        # Bytes 44-51: sequence, ack, future = all zeros
        assert header[44:52] == b'\x00' * 8

    def test_data_offset_field(self):
        header = _build_header("S", "D", 0, 0, 1, 0)
        # Byte 36: data offset als roher Wert (0x0D)
        assert header[36] == ETHERLYNX_DATA_OFFSET


# ============================================================================
# build_ping_packet Tests
# ============================================================================


class TestBuildPingPacket:
    def test_size_is_52(self):
        packet = build_ping_packet()
        assert len(packet) == ETHERLYNX_HEADER_SIZE

    def test_flags_are_fb_and_res(self):
        packet = build_ping_packet()
        assert packet[37] == (Flag.FB | Flag.RES_NEEDED)  # 0x28

    def test_message_id_is_ping(self):
        packet = build_ping_packet()
        assert packet[39] == MessageID.PING

    def test_dest_is_empty(self):
        packet = build_ping_packet()
        # Dest bytes 12-35 should be all zeros (empty serial)
        assert packet[12:36] == b'\x00' * 24

    def test_custom_source_serial(self):
        packet = build_ping_packet("CUSTOM")
        assert packet[:6] == b"CUSTOM"


# ============================================================================
# build_get_parameters_packet Tests
# ============================================================================


class TestBuildGetParametersPacket:
    def _make_param(self, index=0x01, subindex=0x02):
        return ParameterDef(
            name="Test", index=index, subindex=subindex,
            data_type=DataType.UNSIGNED32, module_id=MODULE_COMM_BOARD,
        )

    def test_flags_are_sb_and_res(self):
        param = self._make_param()
        packet = build_get_parameters_packet("SRC", "DST", [param])
        assert packet[37] == (Flag.SB | Flag.RES_NEEDED)  # 0x22

    def test_message_id_is_get_set_parameter(self):
        param = self._make_param()
        packet = build_get_parameters_packet("SRC", "DST", [param])
        assert packet[39] == MessageID.GET_SET_PARAMETER

    def test_count_field(self):
        params = [self._make_param(0x01, i) for i in range(3)]
        packet = build_get_parameters_packet("SRC", "DST", params)
        payload = packet[ETHERLYNX_HEADER_SIZE:]
        # Parameteranzahl als Little-Endian 32-bit
        count = struct.unpack('<I', payload[0:4])[0]
        assert count == 3

    def test_param_entry_structure(self):
        param = self._make_param(0x02, 0x28)
        packet = build_get_parameters_packet("SRC", "DST", [param])
        payload = packet[ETHERLYNX_HEADER_SIZE:]
        # After 4-byte count: 8-byte entry
        entry = payload[4:12]
        assert entry[0] == 0x00  # attr_byte (Get)
        assert entry[1] == 0x88  # module_byte (8 << 4 | 8)
        assert entry[2] == 0x02  # index
        assert entry[3] == 0x28  # subindex
        assert entry[4:8] == b'\x00\x00\x00\x00'  # value = 0 for Get

    def test_total_packet_size(self):
        params = [self._make_param(0x01, i) for i in range(5)]
        packet = build_get_parameters_packet("SRC", "DST", params)
        expected = ETHERLYNX_HEADER_SIZE + 4 + (5 * 8)
        assert len(packet) == expected

    def test_transaction_number(self):
        param = self._make_param()
        packet = build_get_parameters_packet("SRC", "DST", [param], transaction_no=99)
        assert packet[38] == 99


# ============================================================================
# parse_ping_response Tests
# ============================================================================


class TestParsePingResponse:
    def test_valid_response(self, make_ping_response):
        data = make_ping_response("TLX999")
        serial = parse_ping_response(data)
        assert serial == "TLX999"

    def test_too_short(self):
        result = parse_ping_response(b'\x00' * 10)
        assert result is None

    def test_no_response_flag(self):
        data = bytearray(ETHERLYNX_HEADER_SIZE)
        data[0:6] = b"TLX123"
        data[37] = Flag.FB  # No RESPONSE flag
        result = parse_ping_response(bytes(data))
        assert result is None

    def test_empty_serial(self):
        data = bytearray(ETHERLYNX_HEADER_SIZE)
        data[37] = Flag.RESPONSE
        # Source serial is all zeros
        result = parse_ping_response(bytes(data))
        assert result is None


# ============================================================================
# parse_parameter_response Tests
# ============================================================================


class TestParseParameterResponse:
    def _make_param(self, name="test_param", index=0x02, subindex=0x46,
                    data_type=DataType.UNSIGNED32, scale=1.0):
        return ParameterDef(
            name=name, index=index, subindex=subindex,
            data_type=data_type, module_id=MODULE_COMM_BOARD,
            scale=scale,
        )

    def test_single_param(self, make_parameter_response):
        param = TLX_PARAMETERS["grid_power_total"]
        raw = struct.pack('>I', 2903)
        response = make_parameter_response([(param, raw)])
        result = parse_parameter_response(response, [("grid_power_total", param)])
        assert result["grid_power_total"] == 2903.0

    def test_multi_params(self, make_parameter_response):
        p1 = TLX_PARAMETERS["grid_power_total"]
        p2 = TLX_PARAMETERS["operation_mode"]
        raw1 = struct.pack('>I', 5000)
        # operation_mode: UNSIGNED16, rechts-aligniert im 4-Byte-Feld
        raw2 = b'\x00\x00' + struct.pack('>H', 4)
        response = make_parameter_response([(p1, raw1), (p2, raw2)])
        result = parse_parameter_response(response, [("grid_power_total", p1), ("operation_mode", p2)])
        assert result["grid_power_total"] == 5000.0
        assert result["operation_mode"] == 4.0

    def test_scaling(self, make_parameter_response):
        param = TLX_PARAMETERS["pv_voltage_1"]  # scale=0.1
        # UNSIGNED16, rechts-aligniert: 2 Null-Bytes + 2 Wert-Bytes
        raw = b'\x00\x00' + struct.pack('>H', 3520)
        response = make_parameter_response([(param, raw)])
        result = parse_parameter_response(response, [("pv_voltage_1", param)])
        assert result["pv_voltage_1"] == 352.0

    def test_error_bit_skips_param(self, make_parameter_response):
        param = TLX_PARAMETERS["grid_power_total"]
        raw = struct.pack('>I', 999)
        response = make_parameter_response([(param, raw)], error_indices={0})
        result = parse_parameter_response(response, [("grid_power_total", param)])
        assert "grid_power_total" not in result

    def test_identity_mismatch_yields_none(self, make_parameter_response):
        """Echo-Index/Subindex ≠ angefragter Parameter → Wert wird verworfen.

        Schützt gegen positionsbasierte Fehlzuordnung bei korruptem/fremdem
        Paket, das dennoch korrekt korreliert (Defense-in-Depth).
        """
        sent = TLX_PARAMETERS["operation_mode"]
        expected = TLX_PARAMETERS["grid_power_total"]
        # Response trägt die Identität von operation_mode, geparst wird aber als
        # grid_power_total → Index/Subindex passen nicht zusammen.
        response = make_parameter_response([(sent, struct.pack('>I', 1234))])
        result = parse_parameter_response(response, [("grid_power_total", expected)])
        assert result["grid_power_total"] is None

    def test_missing_response_flag(self):
        data = bytearray(ETHERLYNX_HEADER_SIZE + 12)
        data[37] = Flag.SB  # No RESPONSE flag
        result = parse_parameter_response(bytes(data), [])
        assert result == {}

    def test_error_flag(self):
        data = bytearray(ETHERLYNX_HEADER_SIZE + 12)
        data[37] = Flag.RESPONSE | Flag.ERROR
        result = parse_parameter_response(bytes(data), [])
        assert result == {}

    def test_too_short_response(self):
        result = parse_parameter_response(b'\x00' * 10, [])
        assert result == {}

    def test_short_payload(self):
        # Header only, no payload for param count
        data = bytearray(ETHERLYNX_HEADER_SIZE + 2)
        data[37] = Flag.RESPONSE
        result = parse_parameter_response(bytes(data), [])
        assert result == {}


# ============================================================================
# _parse_value Tests
# ============================================================================


class TestParseValue:
    def test_boolean_true(self):
        raw = struct.pack('>I', 1)
        assert _parse_value(raw, DataType.BOOLEAN, DataType.BOOLEAN) == 1.0

    def test_boolean_false(self):
        raw = struct.pack('>I', 0)
        assert _parse_value(raw, DataType.BOOLEAN, DataType.BOOLEAN) == 0.0

    def test_signed8(self):
        # Rechts-aligniert: Wert im letzten Byte
        raw = b'\x00\x00\x00' + struct.pack('>b', -42)
        assert _parse_value(raw, DataType.SIGNED8, DataType.SIGNED8) == -42.0

    def test_signed16(self):
        # Rechts-aligniert: Wert in den letzten 2 Bytes
        raw = b'\x00\x00' + struct.pack('>h', -1000)
        assert _parse_value(raw, DataType.SIGNED16, DataType.SIGNED16) == -1000.0

    def test_signed32(self):
        raw = struct.pack('>i', -100000)
        assert _parse_value(raw, DataType.SIGNED32, DataType.SIGNED32) == -100000.0

    def test_unsigned8(self):
        # Rechts-aligniert: Wert im letzten Byte
        raw = bytes([0, 0, 0, 200])
        assert _parse_value(raw, DataType.UNSIGNED8, DataType.UNSIGNED8) == 200.0

    def test_unsigned16(self):
        # Rechts-aligniert: Wert in den letzten 2 Bytes
        raw = b'\x00\x00' + struct.pack('>H', 50000)
        assert _parse_value(raw, DataType.UNSIGNED16, DataType.UNSIGNED16) == 50000.0

    def test_unsigned32(self):
        raw = struct.pack('>I', 3000000)
        assert _parse_value(raw, DataType.UNSIGNED32, DataType.UNSIGNED32) == 3000000.0

    def test_float(self):
        raw = struct.pack('>f', 3.14)
        result = _parse_value(raw, DataType.FLOAT, DataType.FLOAT)
        assert abs(result - 3.14) < 0.001

    def test_packed_bytes(self):
        raw = struct.pack('>I', 42)
        assert _parse_value(raw, DataType.PACKED_BYTES, DataType.PACKED_BYTES) == 42.0

    def test_packed_words(self):
        raw = struct.pack('>I', 42)
        assert _parse_value(raw, DataType.PACKED_WORDS, DataType.PACKED_WORDS) == 42.0

    def test_wrong_length(self):
        assert _parse_value(b'\x00\x00', 0, DataType.UNSIGNED32) is None

    def test_response_type_zero_uses_expected(self):
        raw = struct.pack('>I', 100)
        # response_type=0, expected=UNSIGNED32
        assert _parse_value(raw, 0, DataType.UNSIGNED32) == 100.0

    def test_unknown_type_fallback(self):
        raw = struct.pack('>I', 77)
        # FIX_POINT (0xC) fällt durch auf default unsigned32 BE
        assert _parse_value(raw, DataType.FIX_POINT, DataType.FIX_POINT) == 77.0


# ============================================================================
# DanfossEtherLynx Klasse Tests
# ============================================================================


class TestDanfossEtherLynx:
    @pytest.mark.asyncio
    async def test_discover_success(self, make_ping_response):
        ping_resp = make_ping_response("INV_SER_001")
        client = DanfossEtherLynx("192.168.1.100")
        with patch.object(client, "_send_receive_async", AsyncMock(return_value=ping_resp)):
            serial = await client.discover()
        assert serial == "INV_SER_001"
        assert client.inverter_serial == "INV_SER_001"
        await client.close()

    @pytest.mark.asyncio
    async def test_discover_timeout(self):
        client = DanfossEtherLynx("192.168.1.100")
        with patch.object(client, "_send_receive_async", AsyncMock(return_value=None)):
            result = await client.discover()
        assert result is None
        assert client.inverter_serial is None
        await client.close()

    @pytest.mark.asyncio
    async def test_read_parameters_triggers_discovery(self, make_ping_response, make_parameter_response):
        ping_resp = make_ping_response("SER123")
        param = TLX_PARAMETERS["grid_power_total"]
        raw = struct.pack('>I', 1500)
        param_resp = make_parameter_response([(param, raw)])

        client = DanfossEtherLynx("192.168.1.100")
        with patch.object(
            client, "_send_receive_async",
            AsyncMock(side_effect=[ping_resp, param_resp])
        ):
            result = await client.read_parameters(["grid_power_total"])

        assert "grid_power_total" in result
        assert result["grid_power_total"] == 1500.0
        await client.close()

    @pytest.mark.asyncio
    async def test_read_parameters_skips_unknown_keys(self):
        """Unbekannte Keys werden gefiltert, bevor überhaupt ein UDP-Request erzeugt wird."""
        client = DanfossEtherLynx("192.168.1.100")
        client._inverter_serial = "SER123"
        mock_send = AsyncMock(return_value=None)
        with patch.object(client, "_send_receive_async", mock_send):
            result = await client.read_parameters(["nonexistent_key"])
        assert result == {}
        # Keine Batches → kein _send_receive_async-Aufruf
        mock_send.assert_not_called()
        await client.close()

    @pytest.mark.asyncio
    async def test_read_all_returns_dict(self, make_parameter_response):
        all_keys = list(TLX_PARAMETERS.keys())
        num_batches = (len(all_keys) + 9) // 10
        responses = []
        for i in range(num_batches):
            batch_start = i * 10
            batch_end = min(batch_start + 10, len(all_keys))
            batch_params = [TLX_PARAMETERS[k] for k in all_keys[batch_start:batch_end]]
            resp = make_parameter_response([(p, struct.pack('>I', 0)) for p in batch_params])
            responses.append(resp)

        client = DanfossEtherLynx("192.168.1.100")
        client._inverter_serial = "SER123"
        with patch.object(client, "_send_receive_async", AsyncMock(side_effect=responses)):
            result = await client.read_all()

        # Jeder Parameter aus der Registry muss in der Antwort enthalten sein
        assert set(result.keys()) == set(TLX_PARAMETERS.keys())
        await client.close()

    @pytest.mark.asyncio
    async def test_async_context_manager(self, make_ping_response):
        ping_resp = make_ping_response("CTX_SER")
        async with DanfossEtherLynx("192.168.1.100") as client:
            with patch.object(client, "_send_receive_async", AsyncMock(return_value=ping_resp)):
                serial = await client.discover()
        assert serial == "CTX_SER"

    @pytest.mark.asyncio
    async def test_close_is_idempotent(self):
        client = DanfossEtherLynx("192.168.1.100")
        await client.close()
        await client.close()

    @pytest.mark.asyncio
    async def test_send_receive_async_opens_connection(self):
        from custom_components.danfoss_tlx.etherlynx import _EtherLynxProtocol
        mock_transport = MagicMock()
        mock_transport.is_closing.return_value = False
        mock_protocol = MagicMock(spec=_EtherLynxProtocol)
        mock_protocol.send_receive = AsyncMock(return_value=b"response")

        with patch("custom_components.danfoss_tlx.etherlynx.asyncio.get_running_loop") as mock_loop_fn:
            mock_loop = MagicMock()
            mock_loop.create_datagram_endpoint = AsyncMock(
                return_value=(mock_transport, mock_protocol)
            )
            mock_loop_fn.return_value = mock_loop

            client = DanfossEtherLynx("192.168.1.100")
            result = await client._send_receive_async(b"packet", 3.0)

        assert result == b"response"
        mock_loop.create_datagram_endpoint.assert_called_once()

    @pytest.mark.asyncio
    async def test_send_receive_async_derives_validator_from_packet(self):
        """_send_receive_async leitet den Korrelations-Validator aus dem Paket ab.

        Der Validator muss die zur Transaktionsnummer/Message ID passende
        Antwort akzeptieren und fremde Pakete ablehnen.
        """
        from custom_components.danfoss_tlx.etherlynx import _EtherLynxProtocol
        client = DanfossEtherLynx("192.168.1.100")
        client._inverter_serial = "SER123"

        # Echtes Get-Parameters-Paket (≥52 Bytes) mit Transaktionsnummer 0x05.
        packet = build_get_parameters_packet(
            source_serial="HA_MASTER",
            dest_serial="SER123",
            parameters=[TLX_PARAMETERS["grid_power_total"]],
            transaction_no=0x05,
        )

        captured = {}

        async def fake_send(pkt, timeout, validate=None):
            captured["validate"] = validate
            return b"ok"

        mock_protocol = MagicMock(spec=_EtherLynxProtocol)
        mock_protocol.send_receive = AsyncMock(side_effect=fake_send)
        with patch.object(client, "_get_connection", AsyncMock(return_value=mock_protocol)):
            result = await client._send_receive_async(packet)

        assert result == b"ok"
        validate = captured["validate"]
        assert validate is not None
        # Passende Antwort (Response-Bit, Message ID 0x02, Transaktion 0x05).
        good = bytearray(ETHERLYNX_HEADER_SIZE)
        good[37] = Flag.RESPONSE
        good[38] = 0x05
        good[39] = MessageID.GET_SET_PARAMETER
        assert validate(bytes(good)) is True
        # Fremde Transaktionsnummer → abgelehnt.
        bad = bytearray(good)
        bad[38] = 0x06
        assert validate(bytes(bad)) is False
        await client.close()

    @pytest.mark.asyncio
    async def test_read_parameters_batch_no_response_raises(self):
        """Batch ohne Antwort scheitert laut (EtherLynxError) nach Retry.

        Eine unvollständige Antwort darf nicht als erfolgreiche Aktualisierung
        mit fehlenden Werten durchgehen.
        """
        client = DanfossEtherLynx("192.168.1.100")
        client._inverter_serial = "SER123"
        mock_send = AsyncMock(return_value=None)
        with patch.object(client, "_send_receive_async", mock_send), pytest.raises(
            EtherLynxError
        ):
            await client.read_parameters(["grid_power_total"])
        # Ein Retry: zweimal gesendet, bevor aufgegeben wird.
        assert mock_send.await_count == 2
        await client.close()

    @pytest.mark.asyncio
    async def test_read_realtime_returns_subset(self, make_parameter_response):
        """read_realtime gibt ausschließlich Echtzeit-Parameter zurück, keine Energie-Parameter."""
        from custom_components.danfoss_tlx.etherlynx import TLX_PARAMETERS

        # Erwartete Echtzeit-Keys (aus read_realtime-Implementierung)
        expected_realtime = {
            "grid_power_total",
            "grid_power_l1", "grid_power_l2", "grid_power_l3",
            "pv_voltage_1", "pv_voltage_2",
            "pv_current_1", "pv_current_2",
            "pv_power_1", "pv_power_2",
            "grid_voltage_l1", "grid_voltage_l2", "grid_voltage_l3",
            "grid_current_l1", "grid_current_l2", "grid_current_l3",
            "grid_frequency_avg",
            "operation_mode",
            "grid_energy_today_total",
        }
        # Energie-spezifische Keys, die NICHT enthalten sein dürfen
        forbidden = {"total_energy", "production_this_year", "production_this_month"}

        def fake_send(packet):
            # Extrahiere die Batch-Parameter aus dem Packet → Response bauen
            from custom_components.danfoss_tlx.etherlynx import ETHERLYNX_HEADER_SIZE
            payload = packet[ETHERLYNX_HEADER_SIZE:]
            num = struct.unpack('<I', payload[0:4])[0]
            batch_params = []
            for i in range(num):
                entry = payload[4 + i * 8: 4 + (i + 1) * 8]
                idx, sub = entry[2], entry[3]
                for p in TLX_PARAMETERS.values():
                    if p.index == idx and p.subindex == sub:
                        batch_params.append(p)
                        break
            return make_parameter_response(
                [(p, struct.pack('>I', 100)) for p in batch_params]
            )

        client = DanfossEtherLynx("192.168.1.100")
        client._inverter_serial = "SER123"
        with patch.object(
            client, "_send_receive_async",
            AsyncMock(side_effect=lambda packet, timeout=None: fake_send(packet)),
        ):
            result = await client.read_realtime()

        assert set(result.keys()) == expected_realtime
        assert expected_realtime.issubset(set(TLX_PARAMETERS.keys()))
        assert forbidden.isdisjoint(set(result.keys()))
        await client.close()

    @pytest.mark.asyncio
    async def test_read_energy_returns_subset(self, make_parameter_response):
        """read_energy gibt ausschließlich Energie-Parameter zurück, keine Echtzeit-Messwerte."""
        from custom_components.danfoss_tlx.etherlynx import TLX_PARAMETERS

        expected_energy = {
            "total_energy", "energy_today",
            "grid_energy_today_total",
            "grid_energy_today_l1", "grid_energy_today_l2", "grid_energy_today_l3",
            "pv_energy_1", "pv_energy_2",
            "production_today_log", "production_this_week",
            "production_this_month", "production_this_year",
        }
        # Echtzeit-Keys dürfen nicht enthalten sein
        forbidden = {"grid_voltage_l1", "grid_frequency_avg", "operation_mode"}

        def fake_send(packet):
            from custom_components.danfoss_tlx.etherlynx import ETHERLYNX_HEADER_SIZE
            payload = packet[ETHERLYNX_HEADER_SIZE:]
            num = struct.unpack('<I', payload[0:4])[0]
            batch_params = []
            for i in range(num):
                entry = payload[4 + i * 8: 4 + (i + 1) * 8]
                idx, sub = entry[2], entry[3]
                for p in TLX_PARAMETERS.values():
                    if p.index == idx and p.subindex == sub:
                        batch_params.append(p)
                        break
            return make_parameter_response(
                [(p, struct.pack('>I', 100)) for p in batch_params]
            )

        client = DanfossEtherLynx("192.168.1.100")
        client._inverter_serial = "SER123"
        with patch.object(
            client, "_send_receive_async",
            AsyncMock(side_effect=lambda packet, timeout=None: fake_send(packet)),
        ):
            result = await client.read_energy()

        assert set(result.keys()) == expected_energy
        assert expected_energy.issubset(set(TLX_PARAMETERS.keys()))
        assert forbidden.isdisjoint(set(result.keys()))
        await client.close()

    def test_transaction_counter_wraps(self):
        client = DanfossEtherLynx("192.168.1.100")
        client._transaction_counter = 254
        assert client._next_transaction() == 255
        assert client._next_transaction() == 0  # wraps at 256
        assert client._next_transaction() == 1

    def test_set_serial_manually(self):
        client = DanfossEtherLynx("192.168.1.100")
        assert client.inverter_serial is None
        client.inverter_serial = "MANUAL_SER"
        assert client.inverter_serial == "MANUAL_SER"

    @pytest.mark.asyncio
    async def test_close_releases_transport(self):
        """close() schließt den Transport und setzt Attribute zurück."""
        client = DanfossEtherLynx("192.168.1.100")
        mock_transport = MagicMock()
        client._transport = mock_transport
        client._protocol = MagicMock()
        await client.close()
        mock_transport.close.assert_called_once()
        assert client._transport is None
        assert client._protocol is None

    @pytest.mark.asyncio
    async def test_get_connection_raises_when_protocol_none(self):
        """_get_connection löst RuntimeError aus wenn _protocol None ist nach create_datagram_endpoint."""
        client = DanfossEtherLynx("192.168.1.100")

        async def fake_create_endpoint(factory, remote_addr):
            return (MagicMock(), None)

        mock_loop = MagicMock()
        mock_loop.create_datagram_endpoint = AsyncMock(side_effect=fake_create_endpoint)
        with patch("asyncio.get_running_loop", return_value=mock_loop), pytest.raises(
            RuntimeError, match="_protocol ist None"
        ):
            await client._get_connection()
        await client.close()

    @pytest.mark.asyncio
    async def test_read_parameters_discover_fails(self):
        """read_parameters gibt leeres Dict zurück wenn Discovery fehlschlägt."""
        client = DanfossEtherLynx("192.168.1.100")
        # No serial set, discover returns None
        with patch.object(client, "discover", AsyncMock(return_value=None)):
            result = await client.read_parameters(["grid_power_total"])
        assert result == {}
        await client.close()

    def test_get_status_text(self):
        """get_status_text gibt lesbaren Modustext zurück."""
        client = DanfossEtherLynx("192.168.1.100")
        text = client.get_status_text(0)
        assert isinstance(text, str)
        assert len(text) > 0


class TestEtherLynxProtocolEdgeCases:
    """Tests für _EtherLynxProtocol send_receive Grenzfälle."""

    @pytest.mark.asyncio
    async def test_send_receive_raises_when_transport_none(self):
        """send_receive löst RuntimeError aus wenn transport None ist."""
        from custom_components.danfoss_tlx.etherlynx import _EtherLynxProtocol
        protocol = _EtherLynxProtocol()
        # transport is None by default
        with pytest.raises(RuntimeError, match="send_receive aufgerufen ohne aktive Verbindung"):
            await protocol.send_receive(b"test", timeout=1.0)

    def test_connection_made_sets_transport(self):
        """connection_made setzt das Transport-Attribut."""
        from custom_components.danfoss_tlx.etherlynx import _EtherLynxProtocol
        protocol = _EtherLynxProtocol()
        mock_transport = MagicMock()
        protocol.connection_made(mock_transport)
        assert protocol.transport is mock_transport

    def test_datagram_received_enqueues_data(self):
        """datagram_received puffert die Daten in der Queue."""
        from custom_components.danfoss_tlx.etherlynx import _EtherLynxProtocol
        protocol = _EtherLynxProtocol()
        protocol.datagram_received(b"response_data", ("192.168.1.1", 48004))
        assert protocol._queue.get_nowait() == b"response_data"

    def test_error_received_enqueues_exception(self):
        """error_received puffert die Exception in der Queue."""
        from custom_components.danfoss_tlx.etherlynx import _EtherLynxProtocol
        protocol = _EtherLynxProtocol()
        exc = OSError("Network error")
        protocol.error_received(exc)
        assert protocol._queue.get_nowait() is exc

    @pytest.mark.asyncio
    async def test_send_receive_returns_data(self):
        """send_receive gibt Antwort-Daten zurück."""
        from custom_components.danfoss_tlx.etherlynx import _EtherLynxProtocol
        protocol = _EtherLynxProtocol()
        mock_transport = MagicMock()
        mock_transport.sendto = MagicMock()
        protocol.transport = mock_transport

        async def deliver_response():
            await asyncio.sleep(0)  # yield to let send_receive run
            protocol.datagram_received(b"response", ("127.0.0.1", 48004))

        asyncio.ensure_future(deliver_response())
        result = await protocol.send_receive(b"request", timeout=1.0)
        assert result == b"response"

    @pytest.mark.asyncio
    async def test_send_receive_oserror_returns_none(self):
        """send_receive gibt None zurück bei OSError."""
        from custom_components.danfoss_tlx.etherlynx import _EtherLynxProtocol
        protocol = _EtherLynxProtocol()
        mock_transport = MagicMock()
        mock_transport.sendto = MagicMock()
        protocol.transport = mock_transport

        async def deliver_error():
            await asyncio.sleep(0)
            protocol.error_received(OSError("network error"))

        asyncio.ensure_future(deliver_error())
        result = await protocol.send_receive(b"request", timeout=1.0)
        assert result is None

    @pytest.mark.asyncio
    async def test_send_receive_timeout_returns_none(self):
        """send_receive gibt None zurück bei Timeout."""
        from custom_components.danfoss_tlx.etherlynx import _EtherLynxProtocol
        protocol = _EtherLynxProtocol()
        mock_transport = MagicMock()
        mock_transport.sendto = MagicMock()
        protocol.transport = mock_transport
        # No response delivered → timeout fires
        result = await protocol.send_receive(b"request", timeout=0.01)
        assert result is None

    def test_datagram_received_buffers_multiple(self):
        """datagram_received puffert mehrere Datagramme in Reihenfolge."""
        from custom_components.danfoss_tlx.etherlynx import _EtherLynxProtocol
        protocol = _EtherLynxProtocol()
        protocol.datagram_received(b"first", ("127.0.0.1", 48004))
        protocol.datagram_received(b"second", ("127.0.0.1", 48004))
        assert protocol._queue.get_nowait() == b"first"
        assert protocol._queue.get_nowait() == b"second"

    @pytest.mark.asyncio
    async def test_send_receive_drains_stale_queue(self):
        """Veraltete Datagramme aus einem früheren Aufruf werden verworfen."""
        from custom_components.danfoss_tlx.etherlynx import _EtherLynxProtocol
        protocol = _EtherLynxProtocol()
        protocol.transport = MagicMock()
        # Stale-Datagramm aus einem „vorherigen" Aufruf vorab einreihen.
        protocol.datagram_received(b"stale", ("127.0.0.1", 48004))

        async def deliver_fresh():
            await asyncio.sleep(0)
            protocol.datagram_received(b"fresh", ("127.0.0.1", 48004))

        asyncio.ensure_future(deliver_fresh())
        result = await protocol.send_receive(b"req", timeout=1.0)
        assert result == b"fresh"


class TestParseValueEdgeCases:
    """Tests für Grenzfälle in _parse_value."""

    def test_struct_error_returns_none(self):
        """_parse_value gibt None zurück bei ungültiger Länge."""
        from custom_components.danfoss_tlx.etherlynx import _parse_value
        # Pass wrong-length bytes to trigger struct.error
        result = _parse_value(b'\x00\x01', 0, int(DataType.FLOAT))  # too short for float
        assert result is None


class TestParseParameterResponseEdgeCases:
    """Tests für Grenzfälle in parse_parameter_response."""

    def test_payload_too_short_breaks_loop(self):
        """parse_parameter_response stoppt wenn Payload zu kurz für nächsten Parameter."""
        param = TLX_PARAMETERS["grid_power_total"]

        # Build a fake response: 52 header bytes + payload
        # Flags byte is at data[37] per parse_parameter_response code
        # From Flag class: RESPONSE = 0x02
        fake_header = bytearray(52)
        fake_header[37] = Flag.RESPONSE  # set RESPONSE flag at correct offset
        # Payload: num_params=1 (first byte) + 3 padding bytes, but NO 8-byte param entries
        # offset=4, offset+8=12 > len(payload)=4 → triggers warning at line 760
        payload = bytes([1]) + b'\x00' * 3
        response = bytes(fake_header) + payload

        result = parse_parameter_response(response, [("grid_power_total", param)])
        assert result == {}


class TestDanfossEtherLynxEdgeCases:
    """Tests für Grenzfälle im EtherLynx-Protokoll."""

    @pytest.mark.asyncio
    async def test_get_connection_reuses_existing_transport(self):
        """_get_connection öffnet keine neue Verbindung wenn Transport bereits aktiv."""
        from custom_components.danfoss_tlx.etherlynx import _EtherLynxProtocol
        mock_transport = MagicMock()
        mock_transport.is_closing.return_value = False
        mock_protocol = MagicMock(spec=_EtherLynxProtocol)

        client = DanfossEtherLynx("192.168.1.100")
        client._transport = mock_transport
        client._protocol = mock_protocol

        result = await client._get_connection()
        assert result is mock_protocol
        mock_transport.is_closing.assert_called_once()

    @pytest.mark.asyncio
    async def test_discover_response_without_valid_serial(self):
        """discover gibt None zurück wenn Antwort empfangen aber Serial nicht erkannt."""
        with patch("custom_components.danfoss_tlx.etherlynx.parse_ping_response", return_value=None):
            client = DanfossEtherLynx("192.168.1.100")
            with patch.object(client, "_send_receive_async", AsyncMock(return_value=b"invalid")):
                serial = await client.discover()
        assert serial is None
        assert client.inverter_serial is None

    def test_parse_parameter_response_param_count_mismatch(self, make_parameter_response):
        """parse_parameter_response: Anzahl-Mismatch wird toleriert."""
        param1 = TLX_PARAMETERS["grid_power_total"]
        param2 = TLX_PARAMETERS["operation_mode"]
        raw1 = struct.pack('>I', 2000)
        raw2 = b'\x00\x00' + struct.pack('>H', 4)

        # Response contains 2 params but we say we only requested 1
        response = make_parameter_response([(param1, raw1), (param2, raw2)])

        # Request only param1, but response has 2 entries
        result = parse_parameter_response(response, [("grid_power_total", param1)])

        # Should still parse the first param even with mismatch
        assert "grid_power_total" in result


# ============================================================================
# Registry Validation Tests
# ============================================================================


class TestRegistry:
    def test_all_parameters_have_valid_data_type(self):
        valid_types = set(DataType)
        for key, param in TLX_PARAMETERS.items():
            assert param.data_type in valid_types, \
                f"Parameter '{key}' hat ungültigen DataType: {param.data_type}"

    def test_operation_modes_cover_all_ranges(self):
        """Alle definierten Bereiche liefern einen Text, nicht 'Unbekannt'."""
        from custom_components.danfoss_tlx.etherlynx import get_operation_mode_text
        test_values = [0, 5, 9, 10, 30, 49, 50, 55, 59, 60, 65, 69, 70, 75, 79, 80, 85, 89]
        for v in test_values:
            text = get_operation_mode_text(v)
            assert "Unbekannt" not in text, f"Modus {v} ist 'Unbekannt'"
        # Werte außerhalb der Bereiche → Unbekannt
        assert "Unbekannt" in get_operation_mode_text(90)
        assert "Unbekannt" in get_operation_mode_text(99)

    def test_event_codes_cover_known_events(self):
        """Bekannte Ereignis-Codes liefern einen Text."""
        from custom_components.danfoss_tlx.etherlynx import get_event_text
        assert get_event_text(0) == "Kein Ereignis"
        assert get_event_text(1) == "Netzspannung L1 zu niedrig"
        assert get_event_text(115) == "Isolationswiderstand PV-Erde zu niedrig"
        # Unbekannter Code → Fallback
        assert get_event_text(999) == "Ereignis 999"
        # Float-Werte werden korrekt auf int konvertiert
        assert get_event_text(0.0) == "Kein Ereignis"

    def test_all_parameters_have_module_id(self):
        for key, param in TLX_PARAMETERS.items():
            assert param.module_id == MODULE_COMM_BOARD, \
                f"Parameter '{key}' hat unerwartete module_id: {param.module_id}"

    def test_parameter_count(self):
        # Sanity check: we expect ~40+ parameters
        assert len(TLX_PARAMETERS) >= 40

    def test_pv_string_3_params_exist(self):
        pv3_keys = [k for k in TLX_PARAMETERS if k.startswith("pv_") and "_3" in k]
        assert len(pv3_keys) >= 3  # voltage, current, power, energy
