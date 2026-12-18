// expect: deserialization
import java.io.*;
class DeserializationObjectInputStream {
    Object t(byte[] b) throws Exception { return new ObjectInputStream(new ByteArrayInputStream(b)).readObject(); }
}
