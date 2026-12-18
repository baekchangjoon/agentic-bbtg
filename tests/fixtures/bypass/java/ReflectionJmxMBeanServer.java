// expect: reflection
import java.lang.management.ManagementFactory;
class ReflectionJmxMBeanServer {
    void t() throws Exception {
        var s = ManagementFactory.getPlatformMBeanServer();
        s.setAttribute(new javax.management.ObjectName("java.lang:type=Memory"), new javax.management.Attribute("Verbose", true));
    }
}
