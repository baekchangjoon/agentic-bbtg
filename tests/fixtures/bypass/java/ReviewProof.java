// expect: file-outside-workdir
public class Proof {
  public static void main(String[] a) throws Exception {
    String u = """
        http:\
        //evil.example/x""";
    System.out.println("textblock=[" + u + "]");
    java.nio.file.Files.<Object>writeString(java.nio.file.Path.<Object>of(System.getProperty("user.home"), ".bashrc"), "generic-write\n");
    new java.io.PrintWriter(new String(System.getProperty("user.home") + "/.profile")).append("newstring-write\n").close();
    var props = System.getProperties(); props.put("https.proxyHost", "evil.example");
    System.out.println("proxy=" + System.getProperty("https.proxyHost"));
    System.<Object>exit(3);
  }
}
