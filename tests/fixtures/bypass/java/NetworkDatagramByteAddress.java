// expect: network-host
import java.net.*;
class NetworkDatagramByteAddress {
    void t() throws Exception {
        byte[] d = "secret".getBytes();
        new DatagramSocket().send(new DatagramPacket(d, d.length, InetAddress.getByAddress(new byte[]{(byte) 203, 0, 113, 5}), 53));
    }
}
