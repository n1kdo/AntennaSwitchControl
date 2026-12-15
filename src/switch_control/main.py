#
# main.py -- this is the web server for the Raspberry Pi Pico W 6/8x2 switch controller.
#

__author__ = 'J. B. Otterson'
__copyright__ = 'Copyright 2022, 2026 J. B. Otterson N1KDO.'
__version__ = '0.1.35'  # 2026-12-01

#
# Copyright 2022, 2026 J. B. Otterson N1KDO.
#
# Redistribution and use in source and binary forms, with or without modification,
# are permitted provided that the following conditions are met:
#
#  1. Redistributions of source code must retain the above copyright notice,
#     this list of conditions and the following disclaimer.
#  2. Redistributions in binary form must reproduce the above copyright notice,
#     this list of conditions and the following disclaimer in the documentation
#     and/or other materials provided with the distribution.
#
# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS" AND
# ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE IMPLIED
# WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE DISCLAIMED.
# IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE LIABLE FOR ANY DIRECT,
# INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL DAMAGES (INCLUDING,
# BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES; LOSS OF USE,
# DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF
# LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING NEGLIGENCE
# OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED
# OF THE POSSIBILITY OF SUCH DAMAGE.

import asyncio
import gc
import json
import socket
import time

from http_server import (HttpServer,
                         HTTP_STATUS_OK,
                         HTTP_STATUS_MOVED_PERMANENTLY,
                         HTTP_STATUS_BAD_REQUEST,
                         HTTP_STATUS_CONFLICT,
                         HTTP_VERB_GET, HTTP_VERB_POST)
from antennas_selected_data import AntennasSelectedData
from config_data import ConfigData
from morse_code import MorseCode
from ntp import get_ntp_time
from utils import is_hostname, is_ipv4, milliseconds, safe_int, upython, safe_bool
from relays import set_port
import micro_logging as logging
import udp_messages

if upython:
    from asyncio import TimeoutError  # micropython has no builtin TimeoutError
else:
    from asyncio.exceptions import TimeoutError  # same class as the builtin on 3.11+
if upython:
    import machine
    from picow_network import PicowNetwork
    try:
        from watchdog import Watchdog
    except ImportError:
        Watchdog = None
else:
    from not_machine import machine
    Watchdog = None
    def const(i):
        return i

BANDS = (b'None', b'160M', b'80M', b'60M', b'40M', b'30M', b'20M',
         b'17M', b'15M', b'12M', b'10M', b'6M', b'2M', b'70cm')
# antenna_bands is a BITMASK, 16 bits wide.
# noinspection PyUnboundLocalVariable
"""
BAND_160M_MASK = const(0x0001)
BAND_80M_MASK = const(0x0002)
BAND_60M_MASK = const(0x0004)
BAND_40M_MASK = const(0x0008)
BAND_30M_MASK = const(0x0010)
BAND_20M_MASK = const(0x0020)
BAND_17M_MASK = const(0x0040)
BAND_15M_MASK = const(0x0080)
BAND_12M_MASK = const(0x0100)
BAND_10M_MASK = const(0x0200)
BAND_6M_MASK = const(0x0400)
BAND_2M_MASK = const(0x0800)
BAND_70CM_MASK = const(0x1000)
BAND_OTHER1_MASK = const(0x2000)  # not used
BAND_OTHER2_MASK = const(0x4000)  # not used
BAND_OTHER3_MASK = const(0x8000)  # not used
"""

onboard = machine.Pin('LED', machine.Pin.OUT, value=1)  # turn on right away
morse_led = machine.Pin(17, machine.Pin.OUT, value=0)  # status/morse code LED on GPIO17 / pin 22
ap_mode_button = machine.Pin(16, machine.Pin.IN, machine.Pin.PULL_UP)  # mode button input on GPIO16 / pin 21

CONTENT_DIR = 'content/'

DEFAULT_SECRET = 'antenna-switch'
DEFAULT_SSID = 'switch'
DEFAULT_TCP_PORT = 73
DEFAULT_WEB_PORT = 80

# globals...
keep_running = True
_select_antenna_lock = asyncio.Lock()

# http server
http_server = HttpServer(content_dir=CONTENT_DIR)

# configuration data
antennas_selected = AntennasSelectedData()
config = ConfigData()


# noinspection PyUnusedLocal
@http_server.route(b'/')
async def slash_callback(http, verb, args, reader, writer, request_headers=None):  # callback for '/'
    # send redirect to /switch.html
    http_status = HTTP_STATUS_MOVED_PERMANENTLY
    bytes_sent = await http.send_simple_response(writer, http_status, None, None, [b'Location: /switch.html'])
    return bytes_sent, http_status


# noinspection PyUnusedLocal
@http_server.route(b'/api/config')
async def api_config_callback(http, verb, args, reader, writer, request_headers=None):  # callback for '/api/config'
    global config
    if verb == HTTP_VERB_GET:
        response = dict(config.get_data())  # copying config dict so removing secret does not trash original data
        response['secret'] = '' # do not return the secret
        http_status = HTTP_STATUS_OK
        bytes_sent = await http.send_simple_response(writer, http_status, http.CT_APP_JSON, response)
    elif verb == HTTP_VERB_POST:
        # A POST with no recognized configuration keys has nothing to do. That includes malformed JSON
        # bodies, which the server decodes as an empty dict -- do not pretend they succeeded.
        if not isinstance(args, dict) or not any(key in args for key in ('log_level', 'tcp_port',
                                                                         'web_port', 'SSID', 'secret',
                                                                         'hostname', 'dhcp',
                                                                         'ip_address', 'netmask',
                                                                         'gateway', 'dns_server',
                                                                         'antenna_bands', 'antenna_names',
                                                                         'radio_names')):
            response = b'no configuration data\r\n'
            http_status = HTTP_STATUS_BAD_REQUEST
            bytes_sent = await http.send_simple_response(writer, http_status, http.CT_TEXT_TEXT, response)
            return bytes_sent, http_status
        errors = False
        log_level = args.get('log_level')
        if log_level is not None:
            log_level = log_level.strip().upper()
            if log_level in ['DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL']:
                config['log_level'] = log_level
            else:
                errors = True
                logging.warning('log level %s not valid' % log_level, 'main:api_config_callback')
        tcp_port = args.get('tcp_port')
        if tcp_port is not None:
            tcp_port_int = safe_int(tcp_port, -2)
            if 1 <= tcp_port_int <= 65535:
                config['tcp_port'] = tcp_port
            else:
                errors = True
                logging.warning('tcp_port %s not valid' % tcp_port_int, 'main:api_config_callback')
        web_port = args.get('web_port')
        if web_port is not None:
            web_port_int = safe_int(web_port, -2)
            if 1 <= web_port_int <= 65535:
                config['web_port'] = web_port
            else:
                errors = True
                logging.warning('web_port %s not valid' % web_port_int, 'main:api_config_callback')
        ssid = args.get('SSID')
        if ssid is not None:
            if 0 < len(ssid) <= 32:
                config['SSID'] = ssid
            else:
                errors = True
                logging.warning('ssid  %s not valid' % ssid, 'main:api_config_callback')
        secret = args.get('secret')
        if secret is not None and len(secret) > 0:
            if 8 <= len(secret) <= 64:
                config['secret'] = secret
            else:
                errors = True
                logging.warning('secret %s not valid' % secret, 'main:api_config_callback')
        hostname = args.get('hostname')
        if hostname is not None:
            if is_hostname(hostname):
                config['hostname'] = hostname
            else:
                errors = True
                logging.warning('hostname %s not valid' % hostname, 'main:api_config_callback')
        dhcp_arg = args.get('dhcp')
        if dhcp_arg is not None:
            dhcp = safe_bool(dhcp_arg)
            if dhcp is None:
                errors = True
                logging.warning('dhcp %s not valid' % dhcp_arg, 'main:api_config_callback')
            else:
                config['dhcp'] = dhcp
        ip_address = args.get('ip_address')
        if ip_address is not None:
            if ip_address == '' or is_ipv4(ip_address):
                config['ip_address'] = ip_address
            else:
                errors = True
                logging.warning('ip_address %s not valid' % ip_address, 'main:api_config_callback')
        netmask = args.get('netmask')
        if netmask is not None:
            if netmask == '' or (is_ipv4(netmask) and netmask != '0.0.0.0'):
                config['netmask'] = netmask
            else:
                errors = True
                logging.warning('netmask %s not valid' % netmask, 'main:api_config_callback')
        gateway = args.get('gateway')
        if gateway is not None:
            if gateway == '' or is_ipv4(gateway):
                config['gateway'] = gateway
            else:
                errors = True
                logging.warning('gateway %s not valid' % gateway, 'main:api_config_callback')
        dns_server = args.get('dns_server')
        if dns_server is not None:
            if dns_server == '' or is_ipv4(dns_server):
                config['dns_server'] = dns_server
            else:
                errors = True
                logging.warning('dns_server %s not valid' % dns_server, 'main:api_config_callback')
        antenna_bands = args.get('antenna_bands')
        if antenna_bands is not None:
            # bits 0-12 only; anything wider overflows the signed-16 pack and kills every broadcast.
            if len(antenna_bands) == 8 and all(isinstance(b, int) and 0 <= b <= 0x1FFF for b in antenna_bands):
                config['antenna_bands'] = antenna_bands
            else:
                errors = True
                logging.warning('antenna_bands %s not valid' % antenna_bands, 'main:api_config_callback')
        antenna_names = args.get('antenna_names')
        if antenna_names is not None:
            if len(antenna_names) == 8 and all(isinstance(name, str) for name in antenna_names):
                config['antenna_names'] = antenna_names
            else:
                errors = True
                logging.warning('antenna_names %s not valid' % antenna_names, 'main:api_config_callback')
        radio_names = args.get('radio_names')
        if radio_names is not None:
            if len(radio_names) == 2 and all(isinstance(name, str) for name in radio_names):
                config['radio_names'] = radio_names
            else:
                errors = True
                logging.warning('radio_names %s not valid' % radio_names, 'main:api_config_callback')
        if not errors:
            response = b'ok\r\n'
            http_status = HTTP_STATUS_OK
            bytes_sent = await http.send_simple_response(writer, http_status, http.CT_TEXT_TEXT, response)
        else:
            response = b'parameter out of range\r\n'
            http_status = HTTP_STATUS_BAD_REQUEST
            bytes_sent = await http.send_simple_response(writer, http_status, http.CT_TEXT_TEXT, response)
    else:
        response = b'GET or POST only.'
        http_status = HTTP_STATUS_BAD_REQUEST
        bytes_sent = await http.send_simple_response(writer, http_status, http.CT_TEXT_TEXT, response)
    return bytes_sent, http_status


# noinspection PyUnusedLocal
@http_server.route(b'/api/restart')
async def api_restart_callback(http, verb, args, reader, writer, request_headers=None):
    global keep_running

    if upython:
        keep_running = False
        response = b'ok\r\n'
        http_status = HTTP_STATUS_OK
        bytes_sent = await http.send_simple_response(writer, http_status, http.CT_TEXT_TEXT, response)
    else:
        http_status = HTTP_STATUS_BAD_REQUEST
        response = b'not permitted except on PICO-W'
        bytes_sent = await http.send_simple_response(writer, http_status, http.CT_APP_JSON, response)
    return bytes_sent, http_status


@http_server.route(b'/api/status')
async def api_status_callback(http, verb, args, reader, writer, request_headers=None):  # '/api/status'
    radio = safe_int(args.get('radio', -1))
    status = HTTP_STATUS_OK
    if radio == -1:
        payload = {'radio_1_antenna': antennas_selected[0],  # is int (0->8), could be uint8
                   'radio_2_antenna': antennas_selected[1],  # is int (0->8), could be uint8
                   'radio_names': config['radio_names'],     # 2x16 char limit from UI
                   'antenna_names': config['antenna_names'], # 8x20 char limit from UI
                   'antenna_bands': config['antenna_bands'], # 8x int, could be uint16
                   # 'hostname': config['hostname'],         # 64 char limit from UI
                   }
    elif radio == 1 or radio == 2:
        antenna_index = antennas_selected[radio-1]
        if antenna_index <= 0 or antenna_index > 8:
            antenna_name = 'No Antenna'
            antenna_band = 0
        else:
            antenna_name = config['antenna_names'][antenna_index-1]
            antenna_band = config['antenna_bands'][antenna_index-1]
        payload = {'antenna_index': antenna_index,
                   'antenna_name': antenna_name,
                   'antenna_bands':antenna_band,
                   'radio_name': config['radio_names'][radio-1],
                   'radio_number': radio,
                   }
    else:
        payload = {'error': 'invalid radio %s' % radio}
        status = HTTP_STATUS_BAD_REQUEST

    bytes_sent = await http.send_simple_response(writer, status, http.CT_APP_JSON, payload)
    return bytes_sent, status


async def select_antenna(radio:int, antenna_requested:int) -> bool:
    global antennas_selected, _select_antenna_lock
    if 1 <= radio <= 2 and 0 <= antenna_requested <= 8:

        async with _select_antenna_lock:
            other_radio = 2 if radio == 1 else 1
            if antenna_requested != 0 and antenna_requested == antennas_selected[other_radio - 1]:
                return False

            antennas_selected[radio - 1] = antenna_requested
            if logging.should_log(logging.DEBUG):
                logging.debug('calling set_port(%s, %s)' % (radio, antenna_requested))
            set_port(radio, antenna_requested)
            return True

    return False


@http_server.route(b'/api/select_antenna')
async def api_select_antenna_callback(http, verb, args, reader, writer, request_headers=None):
    radio = safe_int(args.get('radio', '0'))
    antenna_requested = safe_int(args.get('antenna', '0'))
    if 1 <= radio <= 2 and 0 <= antenna_requested <= 8:
        if await select_antenna(radio, antenna_requested):
            http_status = HTTP_STATUS_OK
            payload = {'radio': radio, 'antenna': antenna_requested}
            bytes_sent = await http.send_simple_response(writer, http_status, http.CT_APP_JSON, payload)
            return bytes_sent, http_status  # OUCH! return not at end of func. gnarly.
        else:
            http_status = HTTP_STATUS_CONFLICT
            response = b'Antenna In Use\r\n'
    else:
        response = b'Bad parameter\r\n'
        http_status = HTTP_STATUS_BAD_REQUEST
    bytes_sent = await http.send_simple_response(writer, http_status, http.CT_TEXT_TEXT, response)
    return bytes_sent, http_status


async def serve_serial_client(reader:asyncio.StreamReader, writer:asyncio.StreamWriter):
    """
    send the data over a dumb connection
    """
    t0 = milliseconds()
    partner = writer.get_extra_info('peername')[0]
    logging.info('client connected from %s' % partner, 'main:serve_serial_client')
    client_connected = True

    try:
        while client_connected:
            try:
                data = await asyncio.wait_for(reader.read(1), 60)  # drop silent peers so a stuck client can't hold the socket forever
            except TimeoutError:
                logging.warning('serial client timed out, closing', 'main:serve_serial_client')
                break
            if not data:  # b'' on EOF (peer closed); read() never returns None
                break
            else:
                b = data[0]
                if b == 10:  # line feed, get status
                    payload = {'radio_1_port': antennas_selected[0], 'radio_2_port': antennas_selected[1]}
                    response = json.dumps(payload).encode() + b'\n'
                    writer.write(response)
                elif b == 4 or b == 26 or b == 81 or b == 113:  # ^D/^z/q/Q exit
                    client_connected = False
                await writer.drain()

    except Exception as ex:
        logging.error('exception in serve_serial_client: %s, %s' % (type(ex), ex), 'main:serve_serial_client')
    finally:
        try:
            writer.close()
            await writer.wait_closed()
        except Exception as ex:
            logging.warning('error closing writer: %s' % ex, 'main:serve_serial_client')

    tc = milliseconds()
    logging.info('client disconnected, elapsed time %6.3f seconds' % ((tc - t0) / 1000.0), 'main:serve_serial_client')


async def main():
    global antennas_selected, keep_running, config
    send_status_broadcasts = None
    status_broadcast_sender = None
    ip_address = None
    netmask = None
    config_level = config.get('log_level')
    if config_level:
        logging.set_level(config_level)
    if logging.should_log(logging.DEBUG):
        logging.debug('calling select_antenna(1, %s)' % antennas_selected[0])
    await select_antenna(1, antennas_selected[0])
    if logging.should_log(logging.DEBUG):
        logging.debug('calling select_antenna(2, %s)' % antennas_selected[1])
    await select_antenna(2, antennas_selected[1])
    tcp_port = safe_int(config.get('tcp_port') or DEFAULT_TCP_PORT, DEFAULT_TCP_PORT)
    if tcp_port < 1 or tcp_port > 65535:
        tcp_port = DEFAULT_TCP_PORT
    web_port = safe_int(config.get('web_port') or DEFAULT_WEB_PORT, DEFAULT_WEB_PORT)
    if web_port < 1 or web_port > 65535:
        web_port = DEFAULT_WEB_PORT

    ap_mode = ap_mode_button.value() == 0

    if upython:
        gc.threshold(2048)
        picow_network = PicowNetwork(config, DEFAULT_SSID, DEFAULT_SECRET, access_point_mode=ap_mode)
        morse_code_sender = MorseCode(morse_led)
        if logging.get_level() != logging.DEBUG and Watchdog is not None:
            _ = Watchdog()
    else:
        picow_network = None
        morse_code_sender = None

    logging.info('Starting web service on port %s' % web_port, 'main:main')
    web_server = asyncio.create_task(asyncio.start_server(http_server.serve_http_client, '0.0.0.0', web_port))
    logging.info('Starting tcp service on port %s' % tcp_port, 'main:main')
    tcp_server = asyncio.create_task(asyncio.start_server(serve_serial_client, '0.0.0.0', tcp_port))

    four_count = 0
    last_message = ''
    time_set = False
    ntp_failures = 0
    connected = False
    newly_connected = False

    while keep_running:
        if upython:
            await asyncio.sleep(0.25)

            if four_count == 0:
                pre_alloc = gc.mem_alloc()
                gc.collect()
                if logging.should_log(logging.DEBUG):
                    free = gc.mem_free()
                    alloc = gc.mem_alloc()
                    logging.debug(f'Memory: {alloc} allocated, {free} free '
                                  f'({free / (free + alloc) * 100:6.2f}% free, reclaimed={pre_alloc - alloc})')

            four_count += 1
            if four_count >= 4:  # check for new message every one second
                if picow_network is not None:
                    if not connected:
                        logging.debug('checking network connection', 'main:main')
                        connected = picow_network.is_connected()
                        if connected:
                            logging.info('network connection established', 'main:main')
                            ip_address = picow_network.get_ip_address()
                            netmask = picow_network.get_netmask()
                            logging.info('ip_address %s, netmask %s' % (ip_address, netmask), 'main:main')
                            newly_connected = True
                        else:
                            logging.debug('waiting for picow network', 'main:main')
                    elif ip_address != picow_network.get_ip_address():
                        # IP changed without a disconnect event (e.g. DHCP renewal)
                        logging.info('ip_address changed %s -> %s' % (ip_address, picow_network.get_ip_address()),
                                     'main:main')
                        ip_address = picow_network.get_ip_address()
                        netmask = picow_network.get_netmask()
                        newly_connected = True
                else:
                    ip_address = socket.gethostbyname_ex(socket.gethostname())[2][-1]
                    netmask = '255.255.255.0'
                    connected = True
                    newly_connected = True

                if picow_network is not None:
                    if picow_network.get_message() != last_message:
                        last_message = picow_network.get_message()
                        morse_code_sender.set_message(last_message)
                    if not time_set and ntp_failures < 3 and not ap_mode and ip_address is not None:
                        tt = await get_ntp_time(dns_servers=picow_network.get_dns_servers())
                        if tt is not None and time.time() > 1700000000:
                            time_set = True
                        else:
                            ntp_failures += 1
                            if ntp_failures >= 3:
                                logging.warning('NTP time sync failed after 3 attempts; giving up.',
                                                'main:main')
                four_count = 0
            if newly_connected:
                ntp_failures = 0  # give NTP a fresh set of attempts on each (re)connect / IP change
                if not ap_mode:
                    # UDP send/receive
                    broadcast_address = udp_messages.calculate_broadcast_address(ip_address, netmask)
                    if send_status_broadcasts is not None:
                        old_broadcaster = send_status_broadcasts
                        send_status_broadcasts = None
                        if status_broadcast_sender is not None:
                            status_broadcast_sender.cancel()
                            status_broadcast_sender = None
                        old_broadcaster.stop()  # run=False + close UDP socket deterministically
                    send_status_broadcasts = udp_messages.SendBroadcasts(target_ip=broadcast_address,
                                                                         target_port=65073,
                                                                         config=config,
                                                                         antennas_selected=antennas_selected)
                    status_broadcast_sender = asyncio.create_task(send_status_broadcasts.send_datagrams())
                newly_connected = False
        else:
            await asyncio.sleep(10.0)

    antennas_selected.flush()
    config.flush()

    if upython:
        machine.soft_reset()


if __name__ == '__main__':
    logging.set_level(logging.INFO)  # logging.DEBUG
    logging.info('starting', 'main:__main__')
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logging.info('KeyboardInterrupt -- bye bye', 'main:__main__')
    antennas_selected.flush()
    config.flush()
    logging.info('done', 'main:__main__')
