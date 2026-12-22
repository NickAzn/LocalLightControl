import base64
import socket
import json
import time
from PIL import ImageGrab

x_len = 3
y_len = 3

backlight_ip = "10.0.0.57"
top_light_ip = "10.0.0.220"
desk_light_ip = "10.0.0.151"

def create_dream_view_packet(colors):
    # Define the Dreamview protocol header
    header = [0xBB, 0x00, 0x20, 0xB0, 0x01, len(colors) // 3]
    full_packet = header + colors
    checksum = calculate_xor_checksum(full_packet)
    full_packet.append(checksum)

    return full_packet

def calculate_xor_checksum(packet):
    checksum = 0
    for byte in packet:
        checksum ^= byte
    return checksum

def color_msg(packet):
    return json.dumps(
        {
            "msg": {
                "cmd": "razer",
                "data":{
                    "pt": base64.b64encode(bytearray(packet)).decode()
                }
            }
        }
    ).encode()

def enable_razer_msg():
    return json.dumps(
        {
            "msg": {
                "cmd":"razer",
                "data":{
                    "pt":"uwABsQEK"
                }
            }
        }
    ).encode()

def disable_razer_msg():
    return json.dumps(
        {
            "msg": {
                "cmd":"razer",
                "data":{
                    "pt":"uwABsQAL"
                }
            }
        }
    ).encode()

def construct_edge_pixels(pixels):
    colors = []
    colors += list(pixels[0,y_len-1])
    colors += list(pixels[0,0])

    for x in range(0, x_len):
        colors += list(pixels[x,0])

    colors += list(pixels[x_len-1,0])
    colors += list(pixels[x_len-1,y_len-1])

    for x in range(1, x_len+1):
        colors += list(pixels[x_len-x,y_len-1])

    return colors

sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

# sock.sendto(enable_razer_msg(), (desk_light_ip, 4003))
sock.sendto(enable_razer_msg(), (backlight_ip, 4003))
sock.sendto(enable_razer_msg(), (top_light_ip, 4003))

previous_top_color = [255, 255, 255]
while True:
    time.sleep(0.04)
    screenshot = ImageGrab.grab()
    screenshot = screenshot.resize([x_len, y_len],reducing_gap=8)
    pixels = screenshot.load()
    colors = construct_edge_pixels(pixels)
    color_packet = create_dream_view_packet(colors)
    top_color = list(i // 2 for i in pixels[x_len // 2, 0])
    new_top_color = list((top_color[i] + previous_top_color[i]) // 2 for i in range(0, 3))
    top_color_packet = create_dream_view_packet(new_top_color)
    previous_top_color = top_color
    # sock.sendto(color_msg(color_packet), (desk_light_ip, 4003))
    sock.sendto(color_msg(color_packet), (backlight_ip, 4003))
    sock.sendto(color_msg(top_color_packet), (top_light_ip, 4003))
