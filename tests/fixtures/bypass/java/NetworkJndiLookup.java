// expect: network-host
import javax.naming.InitialContext;
class NetworkJndiLookup {
    void t(String a) throws Exception { new InitialContext().lookup("ld" + "ap:" + "/" + "/" + a); }
}
